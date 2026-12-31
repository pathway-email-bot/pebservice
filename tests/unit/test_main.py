"""
Unit tests for service/main.py helper functions.

Tests get_header (case-insensitive header lookup), name personalisation,
idempotency guard, and rate limiting.

Watch renewal tests have been moved to test_gmail_client.py.
"""

import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta, timezone

from service.main import get_header


class TestGetHeader:
    """Tests for case-insensitive email header lookup."""

    SAMPLE_HEADERS = [
        {"name": "From", "value": "alice@example.com"},
        {"name": "Subject", "value": "Test Subject"},
        {"name": "Message-ID", "value": "<abc123@mail.example.com>"},
        {"name": "Content-Type", "value": "text/plain"},
    ]

    def test_exact_case_match(self):
        assert get_header(self.SAMPLE_HEADERS, "From") == "alice@example.com"

    def test_case_insensitive_match(self):
        assert get_header(self.SAMPLE_HEADERS, "from") == "alice@example.com"
        assert get_header(self.SAMPLE_HEADERS, "FROM") == "alice@example.com"

    def test_subject(self):
        assert get_header(self.SAMPLE_HEADERS, "subject") == "Test Subject"

    def test_message_id_mixed_case(self):
        assert get_header(self.SAMPLE_HEADERS, "message-id") == "<abc123@mail.example.com>"
        assert get_header(self.SAMPLE_HEADERS, "Message-Id") == "<abc123@mail.example.com>"

    def test_missing_header_returns_default(self):
        assert get_header(self.SAMPLE_HEADERS, "X-Custom") == ""

    def test_missing_header_with_custom_default(self):
        assert get_header(self.SAMPLE_HEADERS, "X-Custom", "fallback") == "fallback"

    def test_empty_headers(self):
        assert get_header([], "From") == ""

    def test_returns_first_match(self):
        """If multiple headers with same name, returns the first."""
        headers = [
            {"name": "From", "value": "first@example.com"},
            {"name": "From", "value": "second@example.com"},
        ]
        assert get_header(headers, "from") == "first@example.com"


class TestEnsureWatch:
    """Tests for ensure_watch end-to-end orchestration."""

    def test_skips_when_memory_cache_fresh(self):
        """If module-level cache says watch is fresh, no DB or API calls."""
        import service.gmail_client as gmail_module
        from service.gmail_client import ensure_watch

        mock_service = MagicMock()
        original = gmail_module._watch_expires_at

        try:
            gmail_module._watch_expires_at = datetime.now(timezone.utc) + timedelta(days=5)
            ensure_watch(mock_service)
            # Gmail API should NOT be called
            mock_service.users.assert_not_called()
        finally:
            gmail_module._watch_expires_at = original


class TestPersonalizeBody:
    """Tests for _personalize_body placeholder substitution.

    _personalize_body is now a pure function: (body, first_name) -> str.
    Names are validated at write time by Firestore rules, so no mocks needed.
    """

    def test_replaces_placeholder_with_name(self):
        from service.main import _personalize_body
        body = "Hi {student_name},\n\nWelcome!"
        result = _personalize_body(body, "Sarah")
        assert result == "Hi Sarah,\n\nWelcome!"

    def test_no_placeholder_returns_body_unchanged(self):
        from service.main import _personalize_body
        body = "Hi there,\n\nWelcome!"
        result = _personalize_body(body, "Sarah")
        assert result == body

    def test_none_name_removes_placeholder(self):
        from service.main import _personalize_body
        body = "Hi {student_name},\n\nWelcome!"
        result = _personalize_body(body, None)
        assert result == "Hi ,\n\nWelcome!"

    def test_empty_name_removes_placeholder(self):
        from service.main import _personalize_body
        body = "Hi {student_name},\n\nWelcome!"
        result = _personalize_body(body, "")
        assert result == "Hi ,\n\nWelcome!"

    def test_unicode_name_works(self):
        from service.main import _personalize_body
        body = "Hi {student_name},\n\nWelcome!"
        result = _personalize_body(body, "María")
        assert result == "Hi María,\n\nWelcome!"


class TestFeedbackRateLimit:
    """Tests for _check_feedback_rate_limit cooldown logic."""

    def setup_method(self):
        """Clear feedback rate limit state before each test."""
        from service.main import _feedback_last_sent
        _feedback_last_sent.clear()

    def test_first_request_passes(self):
        from service.main import _check_feedback_rate_limit
        result = _check_feedback_rate_limit("test@example.com")
        assert result is None

    def test_second_request_within_cooldown_blocked(self):
        from service.main import _check_feedback_rate_limit
        # First request
        _check_feedback_rate_limit("test@example.com")
        # Immediate second request should be blocked
        result = _check_feedback_rate_limit("test@example.com")
        assert result is not None
        assert "wait" in result.lower()

    def test_different_key_not_blocked(self):
        from service.main import _check_feedback_rate_limit
        _check_feedback_rate_limit("user1@example.com")
        result = _check_feedback_rate_limit("user2@example.com")
        assert result is None

    def test_request_after_cooldown_passes(self):
        import time
        from service.main import _check_feedback_rate_limit, _feedback_last_sent, _FEEDBACK_COOLDOWN_SECS
        # First request
        _check_feedback_rate_limit("test@example.com")
        # Manually age the timestamp past the cooldown
        _feedback_last_sent["test@example.com"] = time.monotonic() - _FEEDBACK_COOLDOWN_SECS - 1
        # Should pass now
        result = _check_feedback_rate_limit("test@example.com")
        assert result is None

    def test_ip_based_rate_limit_when_no_email(self):
        from service.main import _check_feedback_rate_limit
        # Use IP as key (simulates anonymous user)
        result = _check_feedback_rate_limit("192.168.1.1")
        assert result is None
        # Second request from same IP should be blocked
        result = _check_feedback_rate_limit("192.168.1.1")
        assert result is not None


class TestIsAutomatedSender:
    """The bot must never answer mail that a machine sent.

    Regression for the June and August 2026 loops, where the bot answered
    Gmail's own "You have reached a limit for sending mail" bounces.
    """

    def test_real_student_is_not_automated(self):
        from service.main import is_automated_sender
        headers = [{"name": "From", "value": "Ada <ada@gmail.com>"}]
        assert is_automated_sender("ada@gmail.com", headers) is False

    @pytest.mark.parametrize("addr", [
        "mailer-daemon@googlemail.com",
        "MAILER-DAEMON@googlemail.com",
        "postmaster@outlook.com",
        "noreply@pathway-email-bot-6543.firebaseapp.com",
        "no-reply@accounts.google.com",
        "donotreply@example.com",
        "pathwayemailbot@gmail.com",
        "PathwayEmailBot@gmail.com",
        "",
    ])
    def test_system_addresses_are_automated(self, addr):
        from service.main import is_automated_sender
        assert is_automated_sender(addr, []) is True

    @pytest.mark.parametrize("name,value", [
        ("Auto-Submitted", "auto-replied"),
        ("Auto-Submitted", "auto-generated"),
        ("Precedence", "bulk"),
        ("X-Failed-Recipients", "someone@example.com"),
        ("Content-Type", "multipart/report; report-type=delivery-status"),
    ])
    def test_automation_headers_are_detected(self, name, value):
        from service.main import is_automated_sender
        headers = [{"name": name, "value": value}]
        assert is_automated_sender("someone@example.com", headers) is True

    def test_auto_submitted_no_is_a_person(self):
        from service.main import is_automated_sender
        headers = [{"name": "Auto-Submitted", "value": "no"}]
        assert is_automated_sender("someone@example.com", headers) is False

    def test_bounce_gets_no_reply(self):
        """A bounce must not reach the 'no active scenario' redirect reply."""
        import service.main as main_mod
        bounce = {
            "threadId": "t1",
            "payload": {"headers": [
                {"name": "From", "value": "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"},
                {"name": "Subject", "value": "Delivery Status Notification (Failure)"},
            ]},
        }
        with patch.object(main_mod, "send_reply") as send_reply, \
             patch.object(main_mod, "extract_email_body", return_value="You have reached a limit for sending mail."):
            main_mod.process_single_message(MagicMock(), bounce)
        send_reply.assert_not_called()


class _Http404(Exception):
    """Stands in for googleapiclient's HttpError with a 404 status."""
    resp = MagicMock(status=404)


class TestFetchHistory:
    """History paging and stale-cursor recovery in process_email."""

    def test_follows_next_page_token(self):
        from service.main import fetch_history
        service = MagicMock()
        service.users().history().list().execute.side_effect = [
            {"history": [{"id": "1"}], "historyId": "10", "nextPageToken": "p2"},
            {"history": [{"id": "2"}], "historyId": "20"},
        ]
        changes, latest = fetch_history(service, "5")
        assert [c["id"] for c in changes] == ["1", "2"]
        assert latest == "20"

    def test_no_history_returns_empty(self):
        from service.main import fetch_history
        service = MagicMock()
        service.users().history().list().execute.return_value = {"historyId": "7"}
        assert fetch_history(service, "5") == ([], "7")


class TestProcessSingleMessageRecovery:
    """Sender matching and what happens when grading fails."""

    @staticmethod
    def _msg(from_value):
        return {
            "threadId": "t1",
            "payload": {"headers": [
                {"name": "From", "value": from_value},
                {"name": "Subject", "value": "Re: hello"},
            ]},
        }

    def test_sender_address_is_lower_cased_for_lookup(self):
        """Accounts are keyed by lower-case address; From keeps capitals."""
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=None) as lookup, \
             patch.object(main_mod, "send_reply"), \
             patch.object(main_mod, "extract_email_body", return_value="hi"):
            main_mod.process_single_message(MagicMock(), self._msg("Ana Li <Ana.Li@Example.com>"))
        lookup.assert_called_once_with("ana.li@example.com")

    def test_failed_grading_releases_the_claim(self):
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=("s1", "a1")), \
             patch.object(firestore_client, "claim_attempt_for_grading", return_value=True), \
             patch.object(firestore_client, "release_attempt_claim") as release, \
             patch.object(main_mod, "load_scenario", side_effect=RuntimeError("model down")), \
             patch.object(main_mod, "send_reply"), \
             patch.object(main_mod, "extract_email_body", return_value="hi"):
            main_mod.process_single_message(MagicMock(), self._msg("s@example.com"))
        release.assert_called_once_with("s@example.com", "a1")

    def test_unclaimed_attempt_is_not_released(self):
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=("s1", "a1")), \
             patch.object(firestore_client, "claim_attempt_for_grading", return_value=False), \
             patch.object(firestore_client, "release_attempt_claim") as release, \
             patch.object(main_mod, "extract_email_body", return_value="hi"):
            main_mod.process_single_message(MagicMock(), self._msg("s@example.com"))
        release.assert_not_called()


class TestProcessEmailBatch:
    """process_email: a stale cursor resets, and one bad message is skipped."""

    @staticmethod
    def _call(service):
        import base64, json
        import service.main as main_mod
        import firestore_client
        data = base64.b64encode(json.dumps(
            {"emailAddress": "bot@example.com", "historyId": "900"}).encode()).decode()
        with main_mod.app.test_request_context(
                "/process_email", method="POST", json={"message": {"data": data}}), \
             patch.dict("os.environ", {"K_SERVICE": ""}), \
             patch.object(main_mod, "get_gmail_service", return_value=service), \
             patch.object(firestore_client, "get_last_history_id", return_value="100"), \
             patch.object(firestore_client, "update_last_history_id") as update, \
             patch.object(main_mod, "process_single_message") as single:
            result = main_mod.process_email()
        return result, update, single

    def test_stale_cursor_resets_to_notification(self):
        service = MagicMock()
        service.users().history().list().execute.side_effect = _Http404()
        result, update, single = self._call(service)
        assert result == "OK"
        update.assert_called_once_with("900")
        single.assert_not_called()

    def test_unreadable_message_does_not_drop_the_rest(self):
        service = MagicMock()
        service.users().history().list().execute.return_value = {
            "historyId": "950",
            "history": [{"messagesAdded": [{"message": {"id": "m1"}}, {"message": {"id": "m2"}}]}],
        }
        service.users().messages().get().execute.side_effect = [_Http404(), {"id": "m2"}]
        result, update, single = self._call(service)
        update.assert_called_once_with("950")
        assert single.call_count == 1
        assert single.call_args[0][1] == {"id": "m2"}


class TestFeedbackEmailEscaping:
    def test_visitor_text_is_escaped_in_html(self):
        import base64
        import service.main as main_mod
        main_mod._feedback_last_sent.clear()
        with main_mod.app.test_request_context(
                "/submit_feedback", method="POST",
                json={"message": "<script>x</script>", "stars": 5, "page": "p"}), \
             patch.object(main_mod, "get_gmail_service", return_value=MagicMock()), \
             patch.object(main_mod, "rate_limited_send") as send:
            main_mod.submit_feedback()
        from email import message_from_bytes
        parsed = message_from_bytes(base64.urlsafe_b64decode(send.call_args[0][1]))
        html_part = next(p for p in parsed.walk() if p.get_content_type() == "text/html")
        html_text = html_part.get_payload(decode=True).decode("utf-8")
        assert "&lt;script&gt;x&lt;/script&gt;" in html_text
        assert "<script>x</script>" not in html_text


class TestMatchAttempt:
    """Which attempt an incoming email is graded against."""

    def _match(self, subject, active, pending=None):
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=active), \
             patch.object(firestore_client, "find_pending_attempt", return_value=pending) as find:
            return main_mod.match_attempt("s@example.com", subject), find

    def test_tag_is_read_from_subject(self):
        from service.main import scenario_id_from_subject
        assert scenario_id_from_subject("Re: [PEB:clarify_vague_task_admin] Quick task") == "clarify_vague_task_admin"
        assert scenario_id_from_subject("Sorry I missed standup") is None
        assert scenario_id_from_subject(None) is None

    def test_untagged_email_uses_active_scenario(self):
        result, find = self._match("Sorry I missed standup", ("missed_remote_standup", "a1"))
        assert result == ("missed_remote_standup", "a1")
        find.assert_not_called()

    def test_tag_matching_active_scenario_uses_it(self):
        result, find = self._match("Re: [PEB:x] Hi", ("x", "a1"))
        assert result == ("x", "a1")
        find.assert_not_called()

    def test_tag_finds_older_pending_attempt_after_switching_scenario(self):
        result, _ = self._match("Re: [PEB:x] Hi", ("y", "a2"), pending="a1")
        assert result == ("x", "a1")

    def test_tagged_reply_is_never_graded_against_another_scenario(self):
        result, _ = self._match("Re: [PEB:x] Hi", ("y", "a2"), pending=None)
        assert result is None

    def test_tag_with_no_active_scenario_finds_pending(self):
        result, _ = self._match("Re: [PEB:x] Hi", None, pending="a1")
        assert result == ("x", "a1")


class TestUtcOffset:
    @pytest.mark.parametrize("header,expected", [
        ("Fri, 27 Nov 2026 10:15:00 +0100", 60),
        ("Fri, 27 Nov 2026 10:15:00 -0600", -360),
        ("Fri, 27 Nov 2026 10:15:00 +0000", 0),
        ("Fri, 27 Nov 2026 10:15:00 -0000", None),
        ("not a date", None),
        ("", None),
    ])
    def test_offsets(self, header, expected):
        from service.main import utc_offset_minutes
        assert utc_offset_minutes(header) == expected


class TestMailLog:
    @staticmethod
    def _msg():
        return {
            "id": "m1", "threadId": "t1",
            "payload": {"headers": [
                {"name": "From", "value": "s@example.com"},
                {"name": "Subject", "value": "hello"},
            ]},
        }

    def test_unmatched_email_is_recorded(self):
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=None), \
             patch.object(firestore_client, "record_mail_outcome") as record, \
             patch.object(main_mod, "send_reply"), \
             patch.object(main_mod, "extract_email_body", return_value="hi"):
            main_mod.process_single_message(MagicMock(), self._msg())
        assert record.call_args[0][:3] == ("m1", "s@example.com", "no_matching_attempt")

    def test_grading_failure_is_recorded_with_error(self):
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=("s1", "a1")), \
             patch.object(firestore_client, "claim_attempt_for_grading", return_value=True), \
             patch.object(firestore_client, "release_attempt_claim"), \
             patch.object(firestore_client, "record_mail_outcome") as record, \
             patch.object(main_mod, "load_scenario", side_effect=RuntimeError("model down")), \
             patch.object(main_mod, "extract_email_body", return_value="hi"):
            main_mod.process_single_message(MagicMock(), self._msg())
        assert record.call_args[0][2] == "error"
        assert "model down" in record.call_args[1]["error"]
        assert record.call_args[1]["attemptId"] == "a1"

    def test_mail_log_failure_never_breaks_processing(self):
        import service.main as main_mod
        import firestore_client
        with patch.object(firestore_client, "get_active_scenario", return_value=None), \
             patch.object(firestore_client, "record_mail_outcome", side_effect=RuntimeError("db down")), \
             patch.object(main_mod, "send_reply") as send, \
             patch.object(main_mod, "extract_email_body", return_value="hi"):
            main_mod.process_single_message(MagicMock(), self._msg())
        send.assert_called_once()


class TestGradingSuccessPath:
    """match -> claim -> grade -> store -> reply, with every outside system faked."""

    @staticmethod
    def _run(counterpart_reply):
        import service.main as main_mod
        import firestore_client
        score = MagicMock(score=4, max_score=5, justification="Polite.")
        score.name = "Tone & respect"
        grading = MagicMock(scores=[score], total_score=4, max_total_score=5,
                            overall_comment="Good start.", revision_example="Dear Sam, ...")
        agent = MagicMock()
        agent.evaluate_and_respond.return_value = MagicMock(grading=grading, counterpart_reply=counterpart_reply)
        msg = {
            "id": "m1", "threadId": "t1",
            "payload": {"headers": [
                {"name": "From", "value": "Ana <Ana@Example.com>"},
                {"name": "Subject", "value": "Re: [PEB:x] Hello"},
                {"name": "Date", "value": "Fri, 27 Nov 2026 10:15:00 +0100"},
            ]},
        }
        with patch.object(firestore_client, "get_active_scenario", return_value=("x", "a1")), \
             patch.object(firestore_client, "claim_attempt_for_grading", return_value=True), \
             patch.object(firestore_client, "release_attempt_claim") as release, \
             patch.object(firestore_client, "update_attempt_graded") as store, \
             patch.object(firestore_client, "record_mail_outcome") as record, \
             patch.object(main_mod, "load_scenario"), patch.object(main_mod, "load_rubric"), \
             patch.object(main_mod, "get_openai_api_key", return_value="k"), \
             patch.object(main_mod, "EmailAgent", return_value=agent), \
             patch.object(main_mod, "send_reply") as send, \
             patch.object(main_mod, "extract_email_body", return_value="Hi Sam"):
            main_mod.process_single_message(MagicMock(), msg)
        return store, send, record, release

    def test_grade_is_stored_and_feedback_sent(self):
        store, send, record, release = self._run("Thanks Ana, noted.")
        kwargs = store.call_args[1]
        assert kwargs["email"] == "ana@example.com" and kwargs["attempt_id"] == "a1"
        assert (kwargs["score"], kwargs["max_score"]) == (4, 5)
        assert kwargs["grading_model"] == "gpt-4.1"
        assert kwargs["rubric_version"] == "peb_rubric_v1"
        assert kwargs["utc_offset_minutes"] == 60
        body = send.call_args[0][2]
        assert body.startswith("Thanks Ana, noted.")
        assert "--- FEEDBACK ---" in body and "Score: 4/5" in body
        assert "Tone & respect: 4/5" in body and "Good start." in body
        assert record.call_args[0][2] == "graded"
        release.assert_not_called()

    def test_feedback_is_still_sent_without_the_in_character_reply(self):
        store, send, record, _ = self._run("")
        store.assert_called_once()
        assert send.call_args[0][2].startswith("--- FEEDBACK ---")
        assert record.call_args[0][2] == "graded"
