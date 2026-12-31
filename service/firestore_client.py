"""
Firestore client for managing user attempts and scenarios.
"""
from google.cloud import firestore
from datetime import datetime, timedelta, timezone
from typing import Optional
import hashlib
import uuid

from logging_utils import log_function

# Module-level cached client
_db: firestore.Client | None = None


@log_function
def get_firestore_client():
    """Returns cached Firestore client (uses default credentials in Cloud Functions)."""
    global _db
    if _db is None:
        _db = firestore.Client(database='pathway')
    return _db


def _reset_client():
    """Reset the cached client (for testing only)."""
    global _db
    _db = None

@log_function
def create_attempt(email: str, scenario_id: str, context: dict | None = None) -> str:
    """
    Create new attempt for a user.
    
    Args:
        email: User's email address
        scenario_id: ID of the scenario
        context: Optional request facts stored with the attempt (client IP,
            browser language) so region can be worked out later without
            asking the student
        
    Returns:
        attempt_id: Generated attempt ID
    """
    db = get_firestore_client()
    attempt_id = str(uuid.uuid4())
    
    # Create attempt document
    attempt_ref = db.collection('users').document(email).collection('attempts').document(attempt_id)
    attempt_data = {
        'scenarioId': scenario_id,
        'status': 'pending',
        'startedAt': firestore.SERVER_TIMESTAMP,
    }
    for key, value in (context or {}).items():
        if value:
            attempt_data[key] = value
    attempt_ref.set(attempt_data)
    
    # Update user's active scenario
    user_ref = db.collection('users').document(email)
    user_ref.set({
        'activeScenarioId': scenario_id,
        'activeAttemptId': attempt_id,
    }, merge=True)
    
    return attempt_id

@log_function
def get_active_scenario(email: str) -> Optional[tuple[str, str]]:
    """
    Get the active scenario for a user.
    Reads activeScenarioId and activeAttemptId from the user document
    (set by create_attempt).
    
    Args:
        email: User's email address
        
    Returns:
        (scenario_id, attempt_id) or None if no active scenario
    """
    db = get_firestore_client()
    
    user_ref = db.collection('users').document(email)
    user_doc = user_ref.get()
    
    if not user_doc.exists:
        return None
    
    data = user_doc.to_dict()
    scenario_id = data.get('activeScenarioId')
    attempt_id = data.get('activeAttemptId')
    
    if scenario_id and attempt_id:
        return (scenario_id, attempt_id)
    return None

@log_function
def update_attempt_graded(
    email: str,
    attempt_id: str,
    score: int,
    max_score: int,
    feedback: str,
    rubric_scores: list | None = None,
    revision_example: str = "",
    grading_model: str = "",
    rubric_version: str = "",
    utc_offset_minutes: int | None = None,
):
    """
    Mark attempt as graded with results.
    
    Args:
        email: User's email address
        attempt_id: Attempt ID
        score: Score achieved
        max_score: Maximum possible score
        feedback: Feedback text
        rubric_scores: Per-rubric breakdown (list of dicts with name/score/maxScore/justification)
        revision_example: Example improved version of the student's email
    """
    db = get_firestore_client()
    
    attempt_ref = db.collection('users').document(email).collection('attempts').document(attempt_id)
    update_data = {
        'status': 'graded',
        'score': score,
        'maxScore': max_score,
        'feedback': feedback,
        'gradedAt': firestore.SERVER_TIMESTAMP,
    }
    if rubric_scores is not None:
        update_data['rubricScores'] = rubric_scores
    if revision_example:
        update_data['revisionExample'] = revision_example
    # Which model and rubric produced this score, so scores from before and
    # after a change can be told apart.
    if grading_model:
        update_data['gradingModel'] = grading_model
    if rubric_version:
        update_data['rubricVersion'] = rubric_version
    # Timezone the student's mail client stamped on the email (region hint).
    if utc_offset_minutes is not None:
        update_data['utcOffsetMinutes'] = utc_offset_minutes
    attempt_ref.update(update_data)
    
    # Clear active scenario if this was the active one
    user_ref = db.collection('users').document(email)
    user_doc = user_ref.get()
    if user_doc.exists and user_doc.get('activeAttemptId') == attempt_id:
        user_ref.update({
            'activeScenarioId': None,
            'activeAttemptId': None,
        })


# ============================================================================
# Gmail History Cursor
# ============================================================================

_SYNC_DOC_PATH = ('system', 'gmail_sync')


def get_last_history_id() -> str | None:
    """Read the last-processed Gmail historyId from Firestore."""
    db = get_firestore_client()
    doc_ref = db.collection(_SYNC_DOC_PATH[0]).document(_SYNC_DOC_PATH[1])
    snap = doc_ref.get()
    if snap.exists:
        return snap.to_dict().get('lastHistoryId')
    return None


def update_last_history_id(history_id: str):
    """Write the last-processed Gmail historyId to Firestore."""
    db = get_firestore_client()
    doc_ref = db.collection(_SYNC_DOC_PATH[0]).document(_SYNC_DOC_PATH[1])
    doc_ref.set({'lastHistoryId': history_id}, merge=True)


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def advance_last_history_id(history_id) -> bool:
    """Move the cursor forward to history_id; never backward.

    Two notifications can be handled at once and finish in either order. The
    one that read less history must not pull the cursor back behind the other.
    Returns True if the cursor was written.
    """
    db = get_firestore_client()
    doc_ref = db.collection(_SYNC_DOC_PATH[0]).document(_SYNC_DOC_PATH[1])

    @firestore.transactional
    def _txn(transaction):
        snap = doc_ref.get(transaction=transaction)
        current = (snap.to_dict() or {}).get('lastHistoryId') if snap.exists else None
        new_num, current_num = _as_int(history_id), _as_int(current)
        if new_num is not None and current_num is not None and new_num <= current_num:
            return False
        transaction.set(doc_ref, {'lastHistoryId': history_id}, merge=True)
        return True

    return _txn(db.transaction())


# ============================================================================
# Attempt Claim (idempotent grading)
# ============================================================================

# A claim older than this belongs to a process that died mid-grade (grading
# takes well under a minute), so another caller may take it over.
CLAIM_TIMEOUT_SECS = 600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_stale(stamp, now: datetime, max_age_secs: int) -> bool:
    """True when stamp is missing, unreadable or at least max_age_secs old."""
    if not isinstance(stamp, datetime):
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (now - stamp).total_seconds() >= max_age_secs


def claim_attempt_for_grading(email: str, attempt_id: str, claimed_by: str | None = None) -> bool:
    """Atomically claim an attempt for grading (pending → grading).

    Returns True if this caller won the claim, False if the attempt
    was already claimed or graded by another instance.

    An attempt already in "grading" can be claimed again in two cases:
      - the claim is older than CLAIM_TIMEOUT_SECS (or has no timestamp, as
        claims made before timestamps were stored): the grader died;
      - claimed_by (the Gmail message id) matches the stored claim: the same
        email is being retried after its first run was cut short.
    """
    db = get_firestore_client()
    attempt_ref = (
        db.collection('users').document(email)
        .collection('attempts').document(attempt_id)
    )

    @firestore.transactional
    def _txn(transaction):
        snap = attempt_ref.get(transaction=transaction)
        if not snap.exists:
            return False
        data = snap.to_dict() or {}
        status = data.get('status')
        now = _now()
        if status == 'grading':
            same_message = bool(claimed_by) and data.get('claimedBy') == claimed_by
            if not same_message and not _is_stale(data.get('claimedAt'), now, CLAIM_TIMEOUT_SECS):
                return False
        elif status != 'pending':
            return False
        transaction.update(attempt_ref, {
            'status': 'grading',
            'claimedAt': now,
            'claimedBy': claimed_by,
        })
        return True

    return _txn(db.transaction())


def release_attempt_claim(email: str, attempt_id: str, claimed_by: str | None = None) -> bool:
    """Undo a claim when grading failed (grading → pending).

    When claimed_by is given, a claim that another message has since taken
    over is left alone.

    Returns True if the attempt was put back to pending.
    """
    db = get_firestore_client()
    attempt_ref = (
        db.collection('users').document(email)
        .collection('attempts').document(attempt_id)
    )

    @firestore.transactional
    def _txn(transaction):
        snap = attempt_ref.get(transaction=transaction)
        if not snap.exists:
            return False
        data = snap.to_dict() or {}
        if data.get('status') != 'grading':
            return False
        owner = data.get('claimedBy')
        if claimed_by and owner and owner != claimed_by:
            return False
        transaction.update(attempt_ref, {
            'status': 'pending',
            'claimedAt': firestore.DELETE_FIELD,
            'claimedBy': firestore.DELETE_FIELD,
        })
        return True

    return _txn(db.transaction())


def find_pending_attempt(email: str, scenario_id: str) -> Optional[str]:
    """Newest pending attempt this student has for a scenario, or None.

    Lets an email be matched to its scenario by the [PEB:scenario_id] subject
    tag even after the student has started a different scenario.
    """
    from google.cloud.firestore_v1.base_query import FieldFilter

    db = get_firestore_client()
    query = (
        db.collection('users').document(email).collection('attempts')
        .where(filter=FieldFilter('scenarioId', '==', scenario_id))
        .where(filter=FieldFilter('status', '==', 'pending'))
    )
    newest_id, newest_at = None, None
    for snap in query.stream():
        started = (snap.to_dict() or {}).get('startedAt')
        if newest_id is None or (started and newest_at and started > newest_at) or (started and not newest_at):
            newest_id, newest_at = snap.id, started
    return newest_id


# ============================================================================
# Mail log (one small permanent record per incoming email)
# ============================================================================


def record_mail_outcome(message_id: str, sender: str, outcome: str, **details):
    """Write what happened to one incoming email.

    Cloud Run logs are kept 30 days; this record stays, so a later review can
    count how many emails were graded, skipped (and why) or failed.
    """
    db = get_firestore_client()
    data = {
        'sender': sender,
        'outcome': outcome,
        'at': firestore.SERVER_TIMESTAMP,
        # Processing is over: drop the in-progress marker (begin_mail_processing).
        'processingAt': firestore.DELETE_FIELD,
    }
    data.update({k: v for k, v in details.items() if v not in (None, '')})
    db.collection('mail_log').document(message_id).set(data, merge=True)


# Outcomes worth another try: nothing was sent to the student and the cause
# may clear on its own (model outage, network error). Every other outcome is
# final, and a message with a final outcome is never processed again.
RETRYABLE_MAIL_OUTCOMES = frozenset({'error', 'grading_failed', 'fetch_failed'})

# A message that still fails after this many tries is given up on, so one
# bad email cannot hold the history cursor back for good.
MAX_MAIL_TRIES = 5

# How long one try may own a message before another caller may take it over.
MAIL_LEASE_SECS = 600


def begin_mail_processing(message_id: str) -> str:
    """Decide atomically whether this caller should process an incoming email.

    Returns one of:
      'process'  - go ahead; a try has been counted and the message is marked
                   in progress for MAIL_LEASE_SECS
      'done'     - the message already has a final outcome
      'busy'     - another caller is processing it right now
      'gave_up'  - it failed MAX_MAIL_TRIES times; leave it
    """
    db = get_firestore_client()
    doc_ref = db.collection('mail_log').document(message_id)

    @firestore.transactional
    def _txn(transaction):
        snap = doc_ref.get(transaction=transaction)
        data = (snap.to_dict() or {}) if snap.exists else {}
        outcome = data.get('outcome')
        if outcome and outcome not in RETRYABLE_MAIL_OUTCOMES:
            return 'done'
        now = _now()
        if data.get('processingAt') and not _is_stale(data.get('processingAt'), now, MAIL_LEASE_SECS):
            return 'busy'
        tries = _as_int(data.get('tries')) or 0
        if tries >= MAX_MAIL_TRIES:
            return 'gave_up'
        transaction.set(doc_ref, {'tries': tries + 1, 'processingAt': now}, merge=True)
        return 'process'

    return _txn(db.transaction())


# ============================================================================
# Rate limits shared by every instance
# ============================================================================

RATE_LIMIT_COLLECTION = 'rate_limits'


def check_rate_limits(limits, now: datetime | None = None) -> tuple[str, int] | None:
    """Count one request against several limits, all or nothing.

    limits is a list of (name, key, max_count, window_secs). Each limit has
    one counter document per key and fixed time window. If every counter is
    below its maximum they are all incremented and None is returned. If any
    is full, nothing is incremented and (name, seconds_until_window_ends) of
    the first full one is returned.

    Keys (email addresses, IP addresses) are stored only as a hash. Each
    document carries expireAt so a Firestore TTL policy can delete it.
    """
    db = get_firestore_client()
    now = now or _now()
    epoch = int(now.timestamp())

    entries = []
    for name, key, max_count, window_secs in limits:
        window_index = epoch // window_secs
        key_hash = hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:32]
        doc_id = f"{name}_{window_secs}_{window_index}_{key_hash}"
        window_end = (window_index + 1) * window_secs
        entries.append((
            name, max_count, window_secs, window_end,
            db.collection(RATE_LIMIT_COLLECTION).document(doc_id),
        ))

    @firestore.transactional
    def _txn(transaction):
        # All reads come before any write, as Firestore transactions require.
        counts = []
        for name, max_count, _window_secs, window_end, ref in entries:
            snap = ref.get(transaction=transaction)
            count = (_as_int((snap.to_dict() or {}).get('count')) or 0) if snap.exists else 0
            if count >= max_count:
                return (name, max(1, window_end - epoch))
            counts.append(count)
        for (name, _max_count, window_secs, window_end, ref), count in zip(entries, counts):
            transaction.set(ref, {
                'name': name,
                'windowSecs': window_secs,
                'count': count + 1,
                'expireAt': datetime.fromtimestamp(window_end, tz=timezone.utc) + timedelta(hours=1),
            })
        return None

    return _txn(db.transaction())
