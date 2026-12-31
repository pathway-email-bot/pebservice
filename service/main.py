"""
Pathway Email Bot (PEB) - Cloud Functions Main Entry Point

This file contains THREE separate Google Cloud Functions that share the same codebase:

1. process_email (Cloud Event / Pub/Sub trigger)
   - Triggered by Gmail push notifications when student sends email
   - Fetches email, grades it using EmailAgent + rubric, saves to Firestore, sends reply
   - Deployed as: gcloud functions deploy process_email --trigger-topic=gmail-notifications

2. start_scenario (HTTP trigger)
   - Called by portal frontend to start a scenario (INITIATE or REPLY)
   - Validates Firebase auth, creates Firestore attempt, ensures Gmail watch
   - For REPLY scenarios: also sends starter email via Gmail API
   - Deployed as: gcloud functions deploy start_scenario --trigger-http

3. send_magic_link (HTTP trigger, unauthenticated)
   - Called by portal to send a sign-in magic link via bot's Gmail
   - Generates link via Admin SDK, sends via Gmail API (avoids Firebase's shared domain)
   - Deployed as: gcloud functions deploy send_magic_link --trigger-http --allow-unauthenticated

Both functions deploy from this same source directory (./service) and share:
  - email_agent/ (scenario loading, grading logic, email agent)
  - firestore_client.py (shared utilities)
  - Scenario and rubric JSON files

This architecture is required by Cloud Functions deployment model, which needs a main.py
file at the root of the source directory.
"""

import base64
import html
import json
import os
import re
import logging
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from flask import Flask, Request, request, jsonify

app = Flask(__name__)

import firebase_admin

from email_agent.scenario_loader import load_scenario
from email_agent.rubric_loader import load_rubric
from email_agent.scenario_models import InteractionType
from email_agent.email_agent import EmailAgent, EmailMessage
from logging_utils import log_function, setup_cloud_logging
from gmail_client import (
    get_gmail_service,
    send_reply,
    build_mime_message,
    ensure_watch,
    extract_email_body,
    rate_limited_send,
)
from secret_utils import get_openai_api_key
from auth import verify_token, verify_pubsub_token

# Setup Logging — uses structured JSON on GCP, plain text locally
setup_cloud_logging()
logger = logging.getLogger(__name__)

# Strip whitespace from secrets injected via --set-secrets (can have trailing \r\n)
if os.environ.get('OPENAI_API_KEY'):
    os.environ['OPENAI_API_KEY'] = os.environ['OPENAI_API_KEY'].strip()

# Initialize Firebase Admin (only once, shared by both functions)
try:
    firebase_admin.get_app()
except ValueError:
    firebase_admin.initialize_app()

# Constants
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_RUBRIC_PATH = BASE_DIR / "email_agent/rubrics/peb_rubric_v1.json"
BOT_EMAIL = "pathwayemailbot@gmail.com"
GRADING_MODEL = "gpt-4.1"
CORS_ORIGIN = "https://pathway-email-bot.github.io"

# Canary log to verify logging is working in Cloud Functions
logger.info("PEB Service module loaded. Logging is operational.")


def get_header(headers, name, default=""):
    """Case-insensitive header lookup."""
    name_lower = name.lower()
    return next((h['value'] for h in headers if h['name'].lower() == name_lower), default)


# Local parts that only ever belong to mail systems, never to a student.
_AUTOMATED_LOCAL_PARTS = (
    "mailer-daemon", "postmaster", "noreply", "no-reply", "no_reply",
    "donotreply", "do-not-reply", "bounce", "bounces",
)


def is_automated_sender(sender_email, headers):
    """True when a message came from a machine and must never be answered.

    Answering a bounce is what caused the June and August 2026 mail loops:
    Gmail returned "You have reached a limit for sending mail" from Mail
    Delivery Subsystem, the bot answered it with the "start a scenario first"
    redirect, that answer bounced too, and about 125,000 messages piled up
    each time while real students got nothing.

    Checks, in order: our own address, well-known system local parts, and the
    standard headers automated mail carries (RFC 3834 Auto-Submitted,
    Precedence, X-Failed-Recipients, and a multipart/report body).
    """
    addr = (sender_email or "").strip().lower()
    if not addr or addr == BOT_EMAIL.lower():
        return True
    local = addr.split("@", 1)[0]
    if any(part in local for part in _AUTOMATED_LOCAL_PARTS):
        return True
    auto_submitted = get_header(headers, "Auto-Submitted", "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return True
    if get_header(headers, "Precedence", "").strip().lower() in ("bulk", "junk", "list", "auto_reply"):
        return True
    if get_header(headers, "X-Failed-Recipients", ""):
        return True
    if "multipart/report" in get_header(headers, "Content-Type", "").lower():
        return True
    return False


_SCENARIO_TAG = re.compile(r"\[PEB:([A-Za-z0-9_\-]+)\]")


def scenario_id_from_subject(subject):
    """Scenario named by the [PEB:scenario_id] tag on a starter email, or None."""
    match = _SCENARIO_TAG.search(subject or "")
    return match.group(1) if match else None


def utc_offset_minutes(date_header):
    """Minutes east of UTC from an email Date header, or None if unreadable.

    "-0000" means the sender's zone is unknown (RFC 5322), so it gives None.
    """
    try:
        parsed = parsedate_to_datetime(date_header)
    except (TypeError, ValueError):
        return None
    if parsed is None or parsed.tzinfo is None:
        return None
    return int(parsed.utcoffset().total_seconds() // 60)


def match_attempt(sender_email, subject):
    """Pick the attempt an incoming email belongs to: (scenario_id, attempt_id) or None.

    A reply to a starter email carries [PEB:scenario_id] in its subject. That
    tag wins over the "active scenario" field, so starting a second scenario
    no longer orphans the first, and a reply about scenario A is never graded
    against scenario B. Emails with no tag (the student writes first) use the
    active scenario as before.
    """
    from firestore_client import get_active_scenario, find_pending_attempt

    active = get_active_scenario(sender_email)
    tagged = scenario_id_from_subject(subject)
    if not tagged:
        return active
    if active and active[0] == tagged:
        return active
    attempt_id = find_pending_attempt(sender_email, tagged)
    return (tagged, attempt_id) if attempt_id else None


# ============================================================================
# Name personalisation helpers
# ============================================================================

_STUDENT_NAME_PLACEHOLDER = "{student_name}"


def _personalize_body(body: str, first_name: str | None) -> str:
    """Replace {student_name} placeholder with the student's first name.

    Names are validated at write time by Firestore security rules, so
    any value that made it into Firestore is trusted here.

    If no name is set, the placeholder is removed so
    "Hi {student_name}," gracefully becomes "Hi ,".
    """
    if _STUDENT_NAME_PLACEHOLDER not in body:
        return body

    if first_name:
        return body.replace(_STUDENT_NAME_PLACEHOLDER, first_name)

    # No name — remove placeholder
    return body.replace(_STUDENT_NAME_PLACEHOLDER, "")


# ============================================================================
# Cloud Event Function: process_email
# ============================================================================

@app.route('/process_email', methods=['POST'])
@log_function
def process_email():
    """Triggered by Pub/Sub Push Subscription.

    The message usually comes from Gmail push notifications.
    Secured via Pub/Sub OIDC token verification.
    """
    # Verify Pub/Sub OIDC token (skip in local dev where K_SERVICE is unset)
    if os.environ.get('K_SERVICE') and not verify_pubsub_token(request):
        logger.warning("Rejected /process_email: invalid Pub/Sub token")
        return 'Forbidden', 403

    envelope = request.get_json()
    if not envelope or 'message' not in envelope:
        return 'Bad Request: invalid Pub/Sub message format', 400

    pubsub_message = envelope['message']

    if "data" in pubsub_message:
        message_data = base64.b64decode(pubsub_message["data"]).decode("utf-8")

        try:
            notification = json.loads(message_data)
            email_address = notification.get("emailAddress")
            history_id = notification.get("historyId")

            if not history_id:
                logger.warning("No historyId found in notification")
                return "OK"

            logger.info(f"Processing notification for {email_address}, historyId: {history_id}")

            service = get_gmail_service()
            if not service:
                logger.error("Failed to initialize Gmail service")
                return "OK"

            try:
                from firestore_client import (
                    get_last_history_id, update_last_history_id, advance_last_history_id,
                )

                # Use stored cursor (not notification's historyId) to catch ALL new messages
                stored_id = get_last_history_id()
                effective_id = stored_id or history_id
                logger.info(f"Fetching history: stored={stored_id}, notification={history_id}, using={effective_id}")

                try:
                    changes, new_history_id = fetch_history(service, effective_id)
                except Exception as e:
                    # Gmail answers 404 when the stored cursor is too old to
                    # replay. Without a reset every later notification fails
                    # the same way, so restart from this notification.
                    if getattr(getattr(e, 'resp', None), 'status', None) != 404:
                        raise
                    logger.error(
                        f"History cursor {effective_id} is no longer valid; "
                        f"resetting to {history_id}. Mail between the two is not replayed."
                    )
                    update_last_history_id(history_id)
                    return "OK"

                new_history_id = new_history_id or history_id

                # Process first, advance the cursor after. If this instance
                # dies part-way the cursor has not moved, so the next
                # notification (or Pub/Sub's redelivery of this one) replays
                # the batch. Replaying is harmless: mail_log remembers which
                # messages are finished and they are skipped.
                msg_count, retry = process_history_batch(service, changes)

                if retry:
                    # Not a 2xx, so Pub/Sub delivers this notification again.
                    logger.warning(
                        f"Batch not finished ({retry}); history cursor stays at "
                        f"{effective_id} so the batch is replayed"
                    )
                    return ("Retry later", 429 if retry == 'busy' else 503)

                advance_last_history_id(new_history_id)
                logger.info(f"Advanced history cursor to {new_history_id}")

                if msg_count == 0:
                    logger.info("No new INBOX messages to process since last sync")
                else:
                    logger.info(f"Processed {msg_count} message(s)")

            except Exception as e:
                # The cursor has not moved. Ask Pub/Sub to deliver again
                # rather than wait for the next email to trigger a replay.
                logger.error(f"Error processing email history: {e}", exc_info=True)
                return ("Retry later", 503)

        except json.JSONDecodeError:
            logger.error("Failed to decode JSON from Pub/Sub message")
    else:
        logger.warning("No data in Pub/Sub message")

    return "OK"


def process_history_batch(service, changes):
    """Process every message added in a batch of Gmail history records.

    Returns (processed_count, retry). retry is None when the history cursor
    may move past this batch, 'busy' when another request is still working on
    one of the messages, or 'failed' when a message failed in a way worth
    another try.

    firestore_client.begin_mail_processing is the guard that makes a replay
    safe: a message with a final outcome is skipped, a message in progress
    elsewhere is left alone, and a message that keeps failing is given up on
    after a fixed number of tries so it cannot hold the cursor back for good.
    """
    from firestore_client import (
        begin_mail_processing, record_mail_outcome, RETRYABLE_MAIL_OUTCOMES,
    )

    msg_count = 0
    retry = None
    seen = set()
    for change in changes:
        for record in change.get('messagesAdded', []):
            message_id = record.get('message', {}).get('id')
            if not message_id or message_id in seen:
                continue
            seen.add(message_id)

            try:
                state = begin_mail_processing(message_id)
            except Exception as e:
                # Without the guard a replay could answer the same email
                # twice, so do not process; try the whole batch again later.
                logger.error(f"Could not check mail log for {message_id}: {e}")
                retry = 'failed'
                continue

            if state == 'done':
                logger.info(f"Message {message_id} already handled; skipping")
                continue
            if state == 'gave_up':
                logger.error(f"Message {message_id} failed too many times; giving up on it")
                continue
            if state == 'busy':
                logger.info(f"Message {message_id} is being processed by another request")
                retry = retry or 'busy'
                continue

            logger.info(f"Processing added message ID: {message_id}")
            # One unreadable message (deleted, moved) must not drop the rest
            # of the batch.
            try:
                msg = service.users().messages().get(
                    userId='me', id=message_id, format='full'
                ).execute()
            except Exception as e:
                gone = getattr(getattr(e, 'resp', None), 'status', None) == 404
                logger.warning(f"Could not fetch message {message_id}: {e}")
                try:
                    record_mail_outcome(
                        message_id, '', 'message_gone' if gone else 'fetch_failed',
                        error=type(e).__name__,
                    )
                except Exception as log_error:
                    logger.warning(f"Could not write mail log: {log_error}")
                if not gone:
                    retry = 'failed'
                continue

            outcome = process_single_message(service, msg)
            msg_count += 1
            if isinstance(outcome, str) and outcome in RETRYABLE_MAIL_OUTCOMES:
                retry = 'failed'

    return msg_count, retry


def fetch_history(service, start_history_id):
    """Return (changes, latest_history_id) for INBOX since start_history_id.

    Follows nextPageToken: a busy hour returns more than one page, and
    reading only the first page silently skipped the rest.
    """
    changes = []
    latest = None
    page_token = None
    while True:
        kwargs = dict(userId='me', startHistoryId=start_history_id, labelId='INBOX')
        if page_token:
            kwargs['pageToken'] = page_token
        page = service.users().history().list(**kwargs).execute()
        changes.extend(page.get('history', []))
        latest = page.get('historyId', latest)
        page_token = page.get('nextPageToken')
        if not page_token:
            return changes, latest


@log_function
def process_single_message(service, msg):
    """Parse email content and grade it.

    Returns the outcome written to mail_log (for example 'graded',
    'no_matching_attempt', 'grading_failed').
    """
    outcome_box = {'outcome': 'error'}
    _process_single_message(service, msg, outcome_box)
    return outcome_box['outcome']


def _process_single_message(service, msg, outcome_box):
    sender = 'Unknown'
    sender_email = None
    claimed_attempt_id = None
    outcome = 'error'
    details = {}
    try:
        from firestore_client import (
            update_attempt_graded,
            claim_attempt_for_grading, release_attempt_claim,
        )

        headers = msg.get('payload', {}).get('headers', [])
        subject = get_header(headers, 'Subject', 'No Subject')
        sender = get_header(headers, 'From', 'Unknown')

        # Extract the address from "Name <email@example.com>". Lower-cased
        # because accounts are stored under the lower-cased sign-in address,
        # while a From header keeps whatever capitals the student typed.
        sender_email = (parseaddr(sender)[1] or sender).strip().lower()

        # Extract body using robust MIME parsing
        body = extract_email_body(msg) or "No Body"

        logger.info(f"Email from: {sender_email} | Subject: {subject}")

        # Guard: Don't reply to self or bots to avoid loops
        if is_automated_sender(sender_email, headers):
             logger.info(f"Skipping auto-reply for likely bot/self: {sender}")
             outcome = 'skipped_automated'
             return

        # Find the attempt this email belongs to
        active_scenario = match_attempt(sender_email, subject)

        if not active_scenario:
            logger.warning(f"No active scenario found for {sender_email}")
            outcome = 'no_matching_attempt'
            details['taggedScenarioId'] = scenario_id_from_subject(subject)

            redirect_message = (
                "Thanks for your email! To practice email scenarios, please visit the student portal "
                "and click 'Start' on a scenario first. Then reply to the scenario email you receive.\n\n"
                "Portal: https://pathway-email-bot.github.io/pebservice/"
            )
            send_reply(service, msg, redirect_message)
            return

        scenario_id, attempt_id = active_scenario
        details.update(scenarioId=scenario_id, attemptId=attempt_id)
        logger.info(f"Found active scenario: {scenario_id} (attempt: {attempt_id})")

        # --- Idempotency: atomically claim attempt (pending → grading) ---
        # The message id goes with the claim so a retry of this same email
        # can take its own claim back.
        if not claim_attempt_for_grading(sender_email, attempt_id, claimed_by=msg.get('id')):
            logger.info(f"Attempt {attempt_id} already claimed/graded — skipping")
            outcome = 'already_claimed'
            return
        claimed_attempt_id = attempt_id

        # Load scenario and rubric
        scenario = load_scenario(scenario_id)
        rubric = load_rubric(DEFAULT_RUBRIC_PATH)

        # Get OpenAI API key
        api_key = get_openai_api_key()
        if not api_key:
            logger.error("Missing OPENAI_API_KEY")
            outcome = 'grading_failed'
            return

        logger.info(f"Grading email for scenario {scenario_id} from {sender_email}...")
        outcome = 'grading_failed'  # until the result is stored

        agent = EmailAgent(
            model=GRADING_MODEL,
            temperature=0.2,
            scenario=scenario,
            api_key=api_key
        )

        student_email = EmailMessage(
            sender=sender,
            subject=subject,
            body=body
        )

        prior_thread = agent.build_starter_thread()

        result = agent.evaluate_and_respond(
            prior_thread=prior_thread,
            student_email=student_email,
            rubric=rubric.items
        )

        # Update Firestore with grading results
        if result.grading:
            rubric_scores = [
                {
                    "name": s.name,
                    "score": s.score,
                    "maxScore": s.max_score,
                    "justification": s.justification,
                }
                for s in result.grading.scores
            ]
            update_attempt_graded(
                email=sender_email,
                attempt_id=attempt_id,
                score=result.grading.total_score,
                max_score=result.grading.max_total_score,
                feedback=result.grading.overall_comment,
                rubric_scores=rubric_scores,
                revision_example=result.grading.revision_example,
                grading_model=GRADING_MODEL,
                rubric_version=DEFAULT_RUBRIC_PATH.stem,
                utc_offset_minutes=utc_offset_minutes(get_header(headers, 'Date', '')),
            )
            claimed_attempt_id = None  # graded: nothing left to release
            outcome = 'graded_reply_failed'  # until the reply is sent
            logger.info(f"Grading complete. Updated Firestore: score={result.grading.total_score}/{result.grading.max_total_score}")

        # Send reply. The in-character reply can be missing if that model
        # call failed; the feedback is still sent.
        if result.grading:
            rubric_lines = []
            for s in result.grading.scores:
                line = f"  • {s.name}: {s.score}/{s.max_score}"
                if s.justification:
                    line += f" — {s.justification}"
                rubric_lines.append(line)
            rubric_section = "\n".join(rubric_lines)

            reply_body = (
                (f"{result.counterpart_reply}\n\n" if result.counterpart_reply else "")
                + f"--- FEEDBACK ---\n"
                f"Score: {result.grading.total_score}/{result.grading.max_total_score}\n\n"
                f"Rubric Breakdown:\n{rubric_section}\n\n"
                f"{result.grading.overall_comment}"
            )

            if result.grading.revision_example:
                reply_body += (
                    f"\n\n--- EXAMPLE: How to get 100% ---\n"
                    f"{result.grading.revision_example}"
                )

            send_reply(service, msg, reply_body)
            outcome = 'graded'
        else:
            logger.warning(f"Agent returned empty response for {sender}.")

    except Exception as e:
        logger.error(f"process_single_message FAILED for {sender}: {e}", exc_info=True)
        details['error'] = f"{type(e).__name__}: {e}"[:300]
    finally:
        outcome_box['outcome'] = outcome
        try:
            from firestore_client import record_mail_outcome
            if msg.get('id'):
                record_mail_outcome(msg['id'], sender_email or sender, outcome, **details)
        except Exception as e:
            logger.warning(f"Could not write mail log: {e}")
        # Grading did not finish (model error, missing key, empty result).
        # Put the attempt back to pending so the student's next email is
        # graded, instead of leaving it stuck in "grading" for good.
        if claimed_attempt_id:
            try:
                release_attempt_claim(sender_email, claimed_attempt_id, claimed_by=msg.get('id'))
                logger.warning(f"Released ungraded attempt {claimed_attempt_id} back to pending")
            except Exception as e:
                logger.error(f"Could not release attempt {claimed_attempt_id}: {e}", exc_info=True)


# ============================================================================
# HTTP Cloud Function: start_scenario
# ============================================================================

@app.route('/start_scenario', methods=['POST', 'OPTIONS'])
@log_function
def start_scenario():
    """HTTP Cloud Function to start a scenario for a student.

    Handles both INITIATE and REPLY scenarios:
      - Creates Firestore attempt (server-side, single source of truth)
      - Ensures Gmail watch is active
      - For REPLY scenarios: also sends the starter email from the bot

    Request body:
    {
        "email": "student@example.com",
        "scenarioId": "missed_remote_standup"
    }

    Response:
    {
        "success": true,
        "attemptId": "uuid-here",
        "message": "Scenario started"
    }
    """

    # Handle CORS preflight
    if request.method == 'OPTIONS':
        headers = {
            'Access-Control-Allow-Origin': CORS_ORIGIN,
            'Access-Control-Allow-Methods': 'POST',
            'Access-Control-Allow-Headers': 'Content-Type,Authorization',
            'Access-Control-Max-Age': '3600'
        }
        return ('', 204, headers)

    cors_headers = {
        'Access-Control-Allow-Origin': CORS_ORIGIN,
        'Content-Type': 'application/json',
    }

    try:
        # Verify Firebase ID token
        token_email = verify_token(request)
        if not token_email:
            return {'error': 'Unauthorized: Invalid or missing token'}, 401, cors_headers

        # Parse request JSON
        request_json = request.get_json() or {}
        student_email = request_json.get('email')
        scenario_id = request_json.get('scenarioId')

        if not student_email:
            return {'error': 'Missing email in request'}, 400, cors_headers
        if not scenario_id:
            return {'error': 'Missing scenarioId in request'}, 400, cors_headers

        # Verify user is requesting for their own email
        if student_email != token_email:
            logger.warning(f"Email mismatch: token={token_email}, request={student_email}")
            return {'error': 'Cannot start scenario for another user'}, 403, cors_headers

        # Load scenario
        from firestore_client import get_firestore_client, create_attempt
        db = get_firestore_client()
        scenario_path = BASE_DIR / 'email_agent' / 'scenarios' / f'{scenario_id}.json'
        if not scenario_path.exists():
            logger.warning(f"Scenario not found: {scenario_id}")
            return {'error': f'Scenario not found: {scenario_id}'}, 404, cors_headers

        scenario = load_scenario(scenario_path)
        logger.info(f"Loaded scenario: {scenario_id} (type={scenario.interaction_type})")

        # Ensure Gmail watch is active
        gmail_service = get_gmail_service()
        if not gmail_service:
            logger.error("Failed to initialize Gmail service")
            return {'error': 'Gmail service initialization failed'}, 500, cors_headers

        ensure_watch(gmail_service)

        # For REPLY scenarios, send the starter email BEFORE creating the attempt.
        if scenario.interaction_type == InteractionType.REPLY:
            user_doc = db.collection('users').document(student_email).get()
            first_name = user_doc.to_dict().get('firstName') if user_doc.exists else None

            from_name = scenario.starter_sender_name
            subject = f"[PEB:{scenario_id}] {scenario.starter_subject}"
            body = _personalize_body(scenario.starter_email_body, first_name)

            raw_message = build_mime_message(
                from_addr=BOT_EMAIL,
                from_name=from_name,
                to_addr=student_email,
                subject=subject,
                body=body
            )

            rate_limited_send(gmail_service, raw_message)
            logger.info(f"Starter email sent to {student_email} for scenario {scenario_id}")

        # Create Firestore attempt only after all fallible work succeeds
        attempt_id = create_attempt(student_email, scenario_id, context={
            'clientIp': _get_client_ip(request),
            'language': (request.headers.get('Accept-Language') or '')[:60],
        })
        logger.info(f"Created attempt {attempt_id} for {student_email}")

        return {
            'success': True,
            'attemptId': attempt_id,
            'message': f'Scenario started: {scenario_id}',
        }, 200, cors_headers

    except Exception as e:
        logger.error(f"Error in start_scenario: {e}", exc_info=True)
        return {'error': 'Could not start the scenario. Please try again in a minute.'}, 500, cors_headers


# ============================================================================
# HTTP Cloud Function: send_magic_link (unauthenticated)
# ============================================================================

# Continue URL for magic link — where users land after clicking the link
MAGIC_LINK_CONTINUE_URL = CORS_ORIGIN + "/pebservice/"

# ---------- In-memory rate limiting ----------
# Cloud Functions instances persist between requests, so module-level state
# acts as a per-instance cache. In a scale-out event each instance gets its
# own cache, which means rate limits are "best-effort" — but sufficient to
# stop simple abuse scripts (a determined attacker hitting multiple instances
# isn't stopped, but Gmail's 500/day cap is the hard backstop).
import threading
from collections import deque

_rate_lock = threading.Lock()
_email_last_sent: dict[str, float] = {}              # email → last send timestamp
_ip_request_log: dict[str, deque[float]] = {}        # ip → deque(maxlen=5) of timestamps

# Rate limit constants
_EMAIL_COOLDOWN_SECS = 60   # 1 magic link per email per 60 seconds
_IP_MAX_RPS = 5             # max 5 requests/second per IP
_IP_WINDOW_SECS = 1.0       # sliding window for IP rate limiting


def _get_client_ip(request: Request) -> str:
    """Extract client IP from X-Forwarded-For (set by Cloud Run/Functions)."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        # First IP in comma-separated list is the original client
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _check_rate_limit(email: str, client_ip: str) -> str | None:
    """Return an error message if rate-limited, None if OK."""
    import time
    now = time.monotonic()

    with _rate_lock:
        # --- Per-IP: ring buffer of last 5 request timestamps (O(1)) ---
        if client_ip not in _ip_request_log:
            _ip_request_log[client_ip] = deque(maxlen=_IP_MAX_RPS)

        ring = _ip_request_log[client_ip]
        ring.append(now)  # auto-evicts oldest if full; always counted

        if len(ring) >= _IP_MAX_RPS and (now - ring[0]) < _IP_WINDOW_SECS:
            return "Too many requests. Please wait a moment and try again."

        # --- Per-email cooldown ---
        last = _email_last_sent.get(email)
        if last and (now - last) < _EMAIL_COOLDOWN_SECS:
            remaining = int(_EMAIL_COOLDOWN_SECS - (now - last))
            return (
                "A sign-in link was sent to this address less than a minute ago. "
                "It can take a minute to arrive, so please check your inbox and spam folder. "
                f"You can ask for another link in {remaining}s."
            )

        # Both checks passed — record email send time
        _email_last_sent[email] = now

    return None  # OK


# ---------- Rate limits shared by every instance (Firestore) ----------
# The in-memory checks above only see one instance. These counters live in
# Firestore, so they hold however many instances are running. Sized for a
# cohort of about 150 students signing in within the same hour, many of them
# from one shared address (a classroom or lab), while keeping sign-in emails
# well inside Gmail's 500 messages a day.
_MINUTE, _HOUR, _DAY = 60, 3600, 86400

_MAGIC_EMAIL_PER_MINUTE = 1     # same as the in-memory cooldown
_MAGIC_EMAIL_PER_HOUR = 5
_MAGIC_IP_PER_MINUTE = 20
_MAGIC_IP_PER_HOUR = 200
_MAGIC_GLOBAL_PER_HOUR = 250
_MAGIC_GLOBAL_PER_DAY = 400

_FEEDBACK_IP_PER_10_MIN = 10
_FEEDBACK_IP_PER_HOUR = 40
_FEEDBACK_GLOBAL_PER_HOUR = 60
_FEEDBACK_GLOBAL_PER_DAY = 200

_BUSY_MESSAGE = "Too many requests. Please wait a moment and try again."


def _shared_rate_limit(limits) -> tuple[str, int] | None:
    """Count this request against the shared limits.

    Returns (limit_name, seconds_to_wait) when a limit is reached, else None.
    If the limiter itself fails the request is let through: a Firestore
    problem must not lock every student out of signing in.
    """
    try:
        from firestore_client import check_rate_limits
        return check_rate_limits(limits)
    except Exception as e:
        logger.error(f"Shared rate limiter failed; allowing the request: {e}")
        return None


def _check_magic_link_shared_limit(email: str, client_ip: str) -> str | None:
    """Return an error message if a cross-instance limit is reached, None if OK."""
    hit = _shared_rate_limit([
        ('magic_email_minute', email, _MAGIC_EMAIL_PER_MINUTE, _MINUTE),
        ('magic_email_hour', email, _MAGIC_EMAIL_PER_HOUR, _HOUR),
        ('magic_ip', client_ip, _MAGIC_IP_PER_MINUTE, _MINUTE),
        ('magic_ip', client_ip, _MAGIC_IP_PER_HOUR, _HOUR),
        ('magic_global', 'all', _MAGIC_GLOBAL_PER_HOUR, _HOUR),
        ('magic_global', 'all', _MAGIC_GLOBAL_PER_DAY, _DAY),
    ])
    if not hit:
        return None
    name, wait_secs = hit
    if name == 'magic_email_minute':
        return (
            "A sign-in link was sent to this address less than a minute ago. "
            "It can take a minute to arrive, so please check your inbox and spam folder. "
            f"You can ask for another link in {wait_secs}s."
        )
    if name == 'magic_email_hour':
        return (
            "Several sign-in links were sent to this address in the last hour. "
            "Please check your inbox and spam folder and use the newest one, or try again later."
        )
    if name == 'magic_global':
        return "Sign-in is very busy right now. Please try again in a few minutes."
    return _BUSY_MESSAGE


def _check_feedback_shared_limit(client_ip: str) -> str | None:
    """Return an error message if a cross-instance feedback limit is reached."""
    hit = _shared_rate_limit([
        ('feedback_ip', client_ip, _FEEDBACK_IP_PER_10_MIN, 10 * _MINUTE),
        ('feedback_ip', client_ip, _FEEDBACK_IP_PER_HOUR, _HOUR),
        ('feedback_global', 'all', _FEEDBACK_GLOBAL_PER_HOUR, _HOUR),
        ('feedback_global', 'all', _FEEDBACK_GLOBAL_PER_DAY, _DAY),
    ])
    if not hit:
        return None
    return "Feedback is not available right now. Please try again later."


@app.route('/send_magic_link', methods=['POST', 'OPTIONS'])
@log_function
def send_magic_link():
    """HTTP Cloud Function to send a sign-in magic link via Gmail API.

    Replaces Firebase's default magic link email (sent from the shared
    noreply@...firebaseapp.com domain) with one sent from the bot's own
    Gmail account, which has proper DKIM signing and better deliverability.

    This endpoint is UNAUTHENTICATED because it serves the login flow
    (the user isn't signed in yet). Protections:
      - CORS restricted to CORS_ORIGIN
      - Email format validation
      - Per-email rate limit (1 per 60s)
      - Per-IP rate limit (5 RPS)
      - Limits shared by all instances, counted in Firestore: per email,
        per IP, and a global hourly and daily cap
      - Firebase magic links are one-time-use tokens
      - Gmail API has built-in daily sending limits

    Request body:
    {
        "email": "student@example.com"
    }

    Response:
    {
        "success": true
    }
    """
    import re
    from firebase_admin import auth as firebase_auth

    # Handle CORS preflight
    if request.method == 'OPTIONS':
        headers = {
            'Access-Control-Allow-Origin': CORS_ORIGIN,
            'Access-Control-Allow-Methods': 'POST',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '3600'
        }
        return ('', 204, headers)

    cors_headers = {
        'Access-Control-Allow-Origin': CORS_ORIGIN,
        'Content-Type': 'application/json',
    }

    try:
        # Parse and validate email
        request_json = request.get_json() or {}
        email = request_json.get('email', '').strip().lower()

        if not email:
            return {'error': 'Missing email in request'}, 400, cors_headers

        # Basic email format validation
        if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
            return {'error': 'Invalid email format'}, 400, cors_headers

        # Extract IP and log for abuse debugging
        # (GCP _Default log bucket auto-deletes after 30 days)
        client_ip = _get_client_ip(request)
        logger.info(f"Magic link request: email={email} ip={client_ip}")

        # Rate limiting
        rate_error = (
            _check_rate_limit(email, client_ip)
            or _check_magic_link_shared_limit(email, client_ip)
        )
        if rate_error:
            logger.warning(f"Rate limited: email={email} ip={client_ip} reason={rate_error}")
            return {'error': rate_error}, 429, cors_headers

        # Generate the magic link server-side (does NOT send an email)
        action_code_settings = firebase_auth.ActionCodeSettings(
            url=MAGIC_LINK_CONTINUE_URL,
            handle_code_in_app=True,
        )

        link = firebase_auth.generate_sign_in_with_email_link(
            email, action_code_settings
        )

        logger.info(f"Magic link generated for {email}")

        # Send via Gmail API
        gmail_service = get_gmail_service()
        if not gmail_service:
            logger.error("Failed to initialize Gmail service for magic link")
            return {'error': 'Email service unavailable'}, 500, cors_headers

        email_body = (
            f"Hello,\n\n"
            f"Click the link below to sign in to Pathway Email Bot:\n\n"
            f"{link}\n\n"
            f"This link expires in 1 hour and can only be used once.\n\n"
            f"If you did not request this, you can safely ignore this email.\n\n"
            f"— Pathway Email Bot"
        )

        email_html = f"""\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0; padding:0; background:#f4f4f5; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f4f5; padding:40px 20px;">
    <tr><td align="center">
      <table width="480" cellpadding="0" cellspacing="0" style="background:#ffffff; border-radius:12px; overflow:hidden; box-shadow:0 2px 8px rgba(0,0,0,0.08);">
        <!-- Header -->
        <tr><td style="background:linear-gradient(135deg,#E87722,#C45A00); padding:32px 40px; text-align:center;">
          <h1 style="margin:0; color:#ffffff; font-size:22px; font-weight:600; letter-spacing:-0.3px;">
            &#x1F4E7; Pathway Email Bot
          </h1>
        </td></tr>
        <!-- Body -->
        <tr><td style="padding:36px 40px;">
          <p style="margin:0 0 20px; color:#374151; font-size:16px; line-height:1.6;">
            Hello! Click the button below to sign in:
          </p>
          <table width="100%" cellpadding="0" cellspacing="0">
            <tr><td align="center" style="padding:8px 0 28px;">
              <a href="{link}" target="_blank"
                 style="display:inline-block; background:#E87722; color:#ffffff; padding:14px 40px;
                        border-radius:8px; font-size:16px; font-weight:600; text-decoration:none;
                        letter-spacing:0.2px; box-shadow:0 2px 4px rgba(232,119,34,0.3);">
                Sign in to Pathway Email Bot
              </a>
            </td></tr>
          </table>
          <p style="margin:0 0 6px; color:#6b7280; font-size:13px; line-height:1.5;">
            Or copy and paste this link into your browser:
          </p>
          <p style="margin:0 0 24px; word-break:break-all; color:#E87722; font-size:13px; line-height:1.5;">
            {link}
          </p>
          <hr style="border:none; border-top:1px solid #e5e7eb; margin:0 0 20px;">
          <p style="margin:0; color:#9ca3af; font-size:12px; line-height:1.5;">
            This link expires in 1 hour and can only be used once.<br>
            If you didn&rsquo;t request this email, you can safely ignore it.
          </p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""

        raw_message = build_mime_message(
            from_addr=BOT_EMAIL,
            from_name="Pathway Email Bot",
            to_addr=email,
            subject="Sign in to Pathway Email Bot",
            body=email_body,
            html=email_html,
        )

        rate_limited_send(gmail_service, raw_message)

        logger.info(f"Magic link email sent to {email} via Gmail API")

        return {'success': True}, 200, cors_headers

    except Exception as e:
        logger.error(f"Error in send_magic_link: {e}", exc_info=True)
        return {'error': 'Failed to send sign-in link. Please try again.'}, 500, cors_headers


# ============================================================================
# HTTP Cloud Function: submit_feedback (unauthenticated)
# ============================================================================

# Feedback rate limiting — separate from magic link rate limits
_FEEDBACK_COOLDOWN_SECS = 5   # 1 feedback per 5 seconds per email or IP
_feedback_last_sent: dict[str, float] = {}   # key (email or IP) → timestamp


def _check_feedback_rate_limit(key: str) -> str | None:
    """Return an error message if feedback rate-limited, None if OK."""
    import time
    now = time.monotonic()

    with _rate_lock:
        last = _feedback_last_sent.get(key)
        if last and (now - last) < _FEEDBACK_COOLDOWN_SECS:
            return "Please wait a few seconds before sending more feedback."

        _feedback_last_sent[key] = now

    return None  # OK


@app.route('/submit_feedback', methods=['POST', 'OPTIONS'])
@log_function
def submit_feedback():
    """HTTP Cloud Function to receive user feedback and email it to the bot inbox.

    Unauthenticated — anyone can submit feedback (login page users too).
    Rate-limited to 1 submit per 5 seconds per email or IP on each instance,
    plus per-IP and global caps shared by all instances (Firestore).

    Request body:
    {
        "message": "Great tool!",
        "stars": 4,
        "page": "scenarios",
        "email": "student@example.com",   // optional, auto-filled if logged in
        "consoleErrors": ["error1", ...]   // optional
    }

    Response:
    {
        "success": true
    }
    """

    # Handle CORS preflight
    if request.method == 'OPTIONS':
        headers = {
            'Access-Control-Allow-Origin': CORS_ORIGIN,
            'Access-Control-Allow-Methods': 'POST',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '3600'
        }
        return ('', 204, headers)

    cors_headers = {
        'Access-Control-Allow-Origin': CORS_ORIGIN,
        'Content-Type': 'application/json',
    }

    try:
        request_json = request.get_json() or {}

        message = (request_json.get('message') or '').strip()
        stars = request_json.get('stars')
        page = (request_json.get('page') or 'unknown').strip()
        email = (request_json.get('email') or '').strip().lower()
        console_errors = request_json.get('consoleErrors') or []

        # Validate required fields
        if not message:
            return {'error': 'Message is required'}, 400, cors_headers
        if not isinstance(stars, int) or not (1 <= stars <= 5):
            return {'error': 'Stars must be an integer from 1 to 5'}, 400, cors_headers

        # Rate limit — key on email if provided, otherwise on IP
        client_ip = _get_client_ip(request)
        rate_key = email if email else client_ip
        rate_error = (
            _check_feedback_rate_limit(rate_key)
            or _check_feedback_shared_limit(client_ip)
        )
        if rate_error:
            logger.warning(f"Feedback rate limited: key={rate_key} ip={client_ip}")
            return {'error': rate_error}, 429, cors_headers

        logger.info(f"Feedback received: stars={stars} page={page} email={email or 'anonymous'} ip={client_ip}")

        # Build the feedback email
        star_display = '★' * stars + '☆' * (5 - stars)
        timestamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')

        # Plain text version
        plain_lines = [
            f"New feedback from Pathway Email Bot",
            f"",
            f"Stars: {star_display} ({stars}/5)",
            f"Page:  {page}",
            f"From:  {email or 'anonymous'}",
            f"IP:    {client_ip}",
            f"Time:  {timestamp}",
            f"",
            f"Message:",
            f"{message}",
        ]
        if console_errors:
            plain_lines.append("")
            plain_lines.append("Console Errors:")
            for err in console_errors[:10]:
                plain_lines.append(f"  • {err}")

        email_body = "\n".join(plain_lines)

        # HTML version. Everything typed by the visitor is escaped first.
        message_html = html.escape(message)
        email_html_safe = html.escape(email or 'anonymous')
        page_html = html.escape(page)
        star_html = ''.join(
            f'<span style="color:#F59E0B;font-size:24px;">★</span>' if i < stars
            else f'<span style="color:#D1D5DB;font-size:24px;">☆</span>'
            for i in range(5)
        )

        error_section = ""
        if console_errors:
            error_items = "".join(
                f'<li style="margin-bottom:4px;font-family:monospace;font-size:12px;color:#991B1B;">{html.escape(str(err))}</li>'
                for err in console_errors[:10]
            )
            error_section = f"""
            <tr><td style="padding:16px 32px 24px;">
              <h3 style="margin:0 0 8px;color:#991B1B;font-size:14px;">🐛 Console Errors</h3>
              <ul style="margin:0;padding-left:20px;">{error_items}</ul>
            </td></tr>"""

        email_html = f"""\
<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0; padding:0; background:#f4f4f5; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f4f5; padding:40px 20px;">
    <tr><td align="center">
      <table width="520" cellpadding="0" cellspacing="0" style="background:#ffffff; border-radius:12px; overflow:hidden; box-shadow:0 2px 8px rgba(0,0,0,0.08);">
        <!-- Header -->
        <tr><td style="background:linear-gradient(135deg,#E87722,#C45A00); padding:24px 32px; text-align:center;">
          <h1 style="margin:0; color:#ffffff; font-size:20px; font-weight:600;">
            💬 New Feedback
          </h1>
        </td></tr>
        <!-- Stars -->
        <tr><td style="padding:24px 32px 8px; text-align:center;">
          {star_html}
          <p style="margin:4px 0 0; color:#6B7280; font-size:14px;">{stars} out of 5 stars</p>
        </td></tr>
        <!-- Message -->
        <tr><td style="padding:16px 32px;">
          <h3 style="margin:0 0 8px; color:#374151; font-size:14px;">Message</h3>
          <div style="background:#F9FAFB; border:1px solid #E5E7EB; border-radius:8px; padding:16px; color:#374151; font-size:14px; line-height:1.6; white-space:pre-wrap;">{message_html}</div>
        </td></tr>
        <!-- Metadata -->
        <tr><td style="padding:8px 32px 24px;">
          <table width="100%" cellpadding="4" cellspacing="0" style="font-size:13px; color:#6B7280;">
            <tr><td style="font-weight:600;width:60px;">From</td><td>{email_html_safe}</td></tr>
            <tr><td style="font-weight:600;">Page</td><td>{page_html}</td></tr>
            <tr><td style="font-weight:600;">IP</td><td>{html.escape(client_ip)}</td></tr>
            <tr><td style="font-weight:600;">Time</td><td>{timestamp}</td></tr>
          </table>
        </td></tr>{error_section}
      </table>
    </td></tr>
  </table>
</body>
</html>"""

        # Send via Gmail API to the bot's own inbox
        gmail_service = get_gmail_service()
        if not gmail_service:
            logger.error("Failed to initialize Gmail service for feedback")
            return {'error': 'Email service unavailable'}, 500, cors_headers

        raw_message = build_mime_message(
            from_addr=BOT_EMAIL,
            from_name="PEB Feedback",
            to_addr="michaeltreynolds@gmail.com",
            subject=f"[Feedback] {star_display} — {page} page",
            body=email_body,
            html=email_html,
        )

        rate_limited_send(gmail_service, raw_message)

        logger.info(f"Feedback email sent: stars={stars} from={email or 'anonymous'}")

        return {'success': True}, 200, cors_headers

    except Exception as e:
        logger.error(f"Error in submit_feedback: {e}", exc_info=True)
        return {'error': 'Failed to send feedback. Please try again.'}, 500, cors_headers


# Server-side warmup debounce — skip ensure_watch if checked recently
_last_warmup_at: datetime | None = None
_WARMUP_COOLDOWN_SECS = 600  # 10 minutes


@app.route('/warmup', methods=['GET'])
def warmup():
    """Warm-up endpoint called on portal page load.

    Warms the container (inherent) and ensures the Gmail push-notification
    watch subscription is active. Uses a server-side 10-minute cooldown so
    concurrent page loads don't redundantly call get_gmail_service().

    This endpoint is unauthenticated — it's fire-and-forget from the client.

    IMPORTANT — Watch expiry gap:
    Gmail watches expire after 7 days. If no one uses the service for 7+ days,
    the watch expires and emails sent during the gap generate no Pub/Sub
    notifications. This endpoint renews the watch, but does NOT retroactively
    process missed emails. The backlog is caught up automatically when the NEXT
    email arrives after renewal — process_email's history cursor (stored in
    Firestore) causes history.list to fetch ALL messages since the last cursor,
    including those from the gap period.
    """
    global _last_warmup_at
    now = datetime.now(timezone.utc)

    # Fast path: already checked recently
    if _last_warmup_at and (now - _last_warmup_at).total_seconds() < _WARMUP_COOLDOWN_SECS:
        return jsonify({'status': 'ok', 'watch': 'skipped', 'reason': 'cooldown'}), 200

    try:
        service = get_gmail_service()
        ensure_watch(service)
        _last_warmup_at = now
        return jsonify({'status': 'ok', 'watch': 'checked'}), 200
    except Exception as e:
        # Don't fail the warmup if watch check errors — container is still warm
        _last_warmup_at = now  # still count as checked to avoid retry storms
        logger.warning(f"Warmup watch check failed: {e}", exc_info=True)
        return jsonify({'status': 'ok', 'watch': 'error'}), 200


@app.route('/health', methods=['GET'])
def health_check():
    """Simple health check endpoint. No side effects."""
    return "OK", 200


if __name__ == "__main__":
    # For local testing only. In production, gunicorn is used.
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)

