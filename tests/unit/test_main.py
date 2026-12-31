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
