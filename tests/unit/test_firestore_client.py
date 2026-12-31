"""
Unit tests for service/firestore_client.py.

All Firestore interactions are mocked — no real database calls.
"""

from unittest.mock import patch, MagicMock

import pytest


class TestGetActiveScenario:
    """Tests for get_active_scenario."""

    def test_returns_tuple_when_active(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {
            "activeScenarioId": "missed_remote_standup",
            "activeAttemptId": "abc123",
        }

        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

            from service.firestore_client import get_active_scenario
            result = get_active_scenario("test@example.com")

        assert result == ("missed_remote_standup", "abc123")

    def test_returns_none_for_nonexistent_user(self):
        mock_doc = MagicMock()
        mock_doc.exists = False

        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

            from service.firestore_client import get_active_scenario
            result = get_active_scenario("nonexistent@example.com")

        assert result is None

    def test_returns_none_when_no_active_scenario(self):
        mock_doc = MagicMock()
        mock_doc.exists = True
        mock_doc.to_dict.return_value = {}

        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

            from service.firestore_client import get_active_scenario
            result = get_active_scenario("user@example.com")

        assert result is None


class TestUpdateAttemptGraded:
    """Tests for update_attempt_graded."""

    def test_updates_attempt_document(self):
        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db

            mock_attempt_ref = MagicMock()
            mock_db.collection.return_value.document.return_value \
                .collection.return_value.document.return_value = mock_attempt_ref

            from service.firestore_client import update_attempt_graded
            update_attempt_graded(
                "test@example.com", "abc123", 18, 25, "Good work!",
                rubric_scores=[
                    {"name": "Tone & respect", "score": 4, "maxScore": 5, "justification": "Good tone."},
                    {"name": "Clarity", "score": 5, "maxScore": 5, "justification": "Very clear."},
                ],
                revision_example="Dear Manager, I apologize for..."
            )

            mock_attempt_ref.update.assert_called_once()
            call_args = mock_attempt_ref.update.call_args[0][0]
            assert call_args["status"] == "graded"
            assert call_args["score"] == 18
            assert call_args["maxScore"] == 25
            assert call_args["feedback"] == "Good work!"
            assert len(call_args["rubricScores"]) == 2
            assert call_args["rubricScores"][0]["name"] == "Tone & respect"
            assert call_args["rubricScores"][0]["justification"] == "Good tone."
            assert call_args["revisionExample"] == "Dear Manager, I apologize for..."


class TestGradingMetadataAndRelease:
    """Model/rubric version on graded attempts, and undoing a failed claim."""

    def test_graded_attempt_records_model_and_rubric(self):
        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            attempt_ref = (mock_db.collection.return_value.document.return_value
                           .collection.return_value.document.return_value)

            from service.firestore_client import update_attempt_graded
            update_attempt_graded("s@example.com", "a1", 30, 35, "ok",
                                  grading_model="gpt-4.1", rubric_version="peb_rubric_v1")

            written = attempt_ref.update.call_args[0][0]
            assert written["gradingModel"] == "gpt-4.1"
            assert written["rubricVersion"] == "peb_rubric_v1"

    def test_metadata_is_optional(self):
        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            attempt_ref = (mock_db.collection.return_value.document.return_value
                           .collection.return_value.document.return_value)

            from service.firestore_client import update_attempt_graded
            update_attempt_graded("s@example.com", "a1", 30, 35, "ok")

            written = attempt_ref.update.call_args[0][0]
            assert "gradingModel" not in written and "rubricVersion" not in written

    @pytest.mark.parametrize("status,expected", [("grading", True), ("pending", False), ("graded", False)])
    def test_release_only_undoes_a_grading_claim(self, status, expected):
        snap = MagicMock()
        snap.exists = True
        snap.to_dict.return_value = {"status": status}
        with patch("service.firestore_client.get_firestore_client") as mock_client, \
             patch("service.firestore_client.firestore.transactional", lambda f: f):
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            attempt_ref = (mock_db.collection.return_value.document.return_value
                           .collection.return_value.document.return_value)
            attempt_ref.get.return_value = snap

            from service.firestore_client import release_attempt_claim
            assert release_attempt_claim("s@example.com", "a1") is expected


class TestAttemptContextAndLookup:
    def test_create_attempt_stores_context_and_skips_blanks(self):
        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            attempt_ref = (mock_db.collection.return_value.document.return_value
                           .collection.return_value.document.return_value)

            from service.firestore_client import create_attempt
            create_attempt("s@example.com", "x", context={"clientIp": "1.2.3.4", "language": ""})

            written = attempt_ref.set.call_args[0][0]
            assert written["clientIp"] == "1.2.3.4"
            assert "language" not in written
            assert written["status"] == "pending"

    def test_find_pending_attempt_returns_newest(self):
        from datetime import datetime, timezone

        def snap(doc_id, day):
            s = MagicMock()
            s.id = doc_id
            s.to_dict.return_value = {"startedAt": datetime(2026, 11, day, tzinfo=timezone.utc)}
            return s

        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            query = (mock_db.collection.return_value.document.return_value
                     .collection.return_value.where.return_value.where.return_value)
            query.stream.return_value = [snap("old", 1), snap("new", 20), snap("mid", 10)]

            from service.firestore_client import find_pending_attempt
            assert find_pending_attempt("s@example.com", "x") == "new"

            query.stream.return_value = []
            assert find_pending_attempt("s@example.com", "x") is None

    def test_record_mail_outcome_drops_empty_details(self):
        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            doc = mock_db.collection.return_value.document.return_value

            from service.firestore_client import record_mail_outcome
            record_mail_outcome("m1", "s@example.com", "graded", scenarioId="x", error=None)

            mock_db.collection.assert_called_with("mail_log")
            written = doc.set.call_args[0][0]
            assert written["outcome"] == "graded" and written["scenarioId"] == "x"
            assert "error" not in written


class TestClaimTimeout:
    """A claim left behind by a dead process can be taken over after a timeout."""

    @staticmethod
    def _claim(data, claimed_by=None):
        from datetime import datetime, timezone
        import service.firestore_client as fc
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        snap = MagicMock()
        snap.exists = data is not None
        snap.to_dict.return_value = data
        with patch("service.firestore_client.get_firestore_client") as mock_client, \
             patch("service.firestore_client.firestore.transactional", lambda f: f), \
             patch("service.firestore_client._now", return_value=now):
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            attempt_ref = (mock_db.collection.return_value.document.return_value
                           .collection.return_value.document.return_value)
            attempt_ref.get.return_value = snap
            won = fc.claim_attempt_for_grading("s@example.com", "a1", claimed_by=claimed_by)
            update = mock_db.transaction.return_value.update
            written = update.call_args[0][1] if update.called else None
        return won, written, now

    def test_pending_attempt_is_claimed_with_a_timestamp(self):
        won, written, now = self._claim({"status": "pending"}, claimed_by="m1")
        assert won is True
        assert written == {"status": "grading", "claimedAt": now, "claimedBy": "m1"}

    def test_fresh_claim_cannot_be_taken(self):
        from datetime import timedelta
        from datetime import datetime, timezone
        fresh = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc) - timedelta(minutes=9)
        won, written, _ = self._claim(
            {"status": "grading", "claimedAt": fresh, "claimedBy": "m1"}, claimed_by="m2")
        assert won is False and written is None

    def test_claim_older_than_timeout_can_be_taken(self):
        from datetime import datetime, timedelta, timezone
        old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc) - timedelta(minutes=10, seconds=1)
        won, written, now = self._claim(
            {"status": "grading", "claimedAt": old, "claimedBy": "m1"}, claimed_by="m2")
        assert won is True
        assert written["claimedBy"] == "m2" and written["claimedAt"] == now

    def test_claim_without_timestamp_counts_as_abandoned(self):
        """Attempts stuck in 'grading' from before timestamps were stored."""
        won, _, _ = self._claim({"status": "grading"}, claimed_by="m2")
        assert won is True

    def test_same_message_can_reclaim_its_own_fresh_claim(self):
        from datetime import datetime, timezone
        fresh = datetime(2026, 12, 1, 11, 59, tzinfo=timezone.utc)
        won, _, _ = self._claim(
            {"status": "grading", "claimedAt": fresh, "claimedBy": "m1"}, claimed_by="m1")
        assert won is True

    @pytest.mark.parametrize("data", [None, {"status": "graded"}])
    def test_missing_or_graded_attempt_is_never_claimed(self, data):
        won, written, _ = self._claim(data, claimed_by="m1")
        assert won is False and written is None

    @pytest.mark.parametrize("owner,releaser,expected", [
        ("m1", "m1", True), ("m2", "m1", False), (None, "m1", True), ("m2", None, True),
    ])
    def test_release_leaves_a_claim_taken_over_by_another_message(self, owner, releaser, expected):
        snap = MagicMock()
        snap.exists = True
        snap.to_dict.return_value = {"status": "grading", "claimedBy": owner}
        with patch("service.firestore_client.get_firestore_client") as mock_client, \
             patch("service.firestore_client.firestore.transactional", lambda f: f):
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            attempt_ref = (mock_db.collection.return_value.document.return_value
                           .collection.return_value.document.return_value)
            attempt_ref.get.return_value = snap

            from service.firestore_client import release_attempt_claim
            assert release_attempt_claim("s@example.com", "a1", claimed_by=releaser) is expected
            update = mock_db.transaction.return_value.update
            assert update.called is expected
            if expected:
                assert update.call_args[0][1]["status"] == "pending"


class TestHistoryCursorAdvance:
    @pytest.mark.parametrize("stored,new,expected", [
        ("100", "150", True),     # forward
        ("150", "100", False),    # never backward
        ("150", "150", False),
        ("99", "100", True),      # compared as numbers, not text
        (None, "100", True),      # first sync
        ("100", 150, True),       # Pub/Sub sends the id as a number
    ])
    def test_cursor_only_moves_forward(self, stored, new, expected):
        snap = MagicMock()
        snap.exists = stored is not None
        snap.to_dict.return_value = {"lastHistoryId": stored}
        with patch("service.firestore_client.get_firestore_client") as mock_client, \
             patch("service.firestore_client.firestore.transactional", lambda f: f):
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            doc_ref = mock_db.collection.return_value.document.return_value
            doc_ref.get.return_value = snap

            from service.firestore_client import advance_last_history_id
            assert advance_last_history_id(new) is expected
            write = mock_db.transaction.return_value.set
            assert write.called is expected
            if expected:
                assert write.call_args[0][1] == {"lastHistoryId": new}


class TestBeginMailProcessing:
    @staticmethod
    def _begin(data):
        from datetime import datetime, timezone
        import service.firestore_client as fc
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        snap = MagicMock()
        snap.exists = data is not None
        snap.to_dict.return_value = data
        with patch("service.firestore_client.get_firestore_client") as mock_client, \
             patch("service.firestore_client.firestore.transactional", lambda f: f), \
             patch("service.firestore_client._now", return_value=now):
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            mock_db.collection.return_value.document.return_value.get.return_value = snap
            state = fc.begin_mail_processing("m1")
            mock_db.collection.assert_called_with("mail_log")
            write = mock_db.transaction.return_value.set
            written = write.call_args[0][1] if write.called else None
        return state, written, now

    def test_new_message_is_processed_and_counted(self):
        state, written, now = self._begin(None)
        assert state == "process"
        assert written == {"tries": 1, "processingAt": now}

    @pytest.mark.parametrize("outcome", [
        "graded", "graded_reply_failed", "no_matching_attempt",
        "skipped_automated", "already_claimed", "message_gone",
    ])
    def test_final_outcome_is_never_processed_again(self, outcome):
        state, written, _ = self._begin({"outcome": outcome, "tries": 1})
        assert state == "done" and written is None

    @pytest.mark.parametrize("outcome", ["error", "grading_failed", "fetch_failed"])
    def test_failed_message_gets_another_try(self, outcome):
        state, written, _ = self._begin({"outcome": outcome, "tries": 2})
        assert state == "process" and written["tries"] == 3

    def test_gives_up_after_max_tries(self):
        from service.firestore_client import MAX_MAIL_TRIES
        state, written, _ = self._begin({"outcome": "grading_failed", "tries": MAX_MAIL_TRIES})
        assert state == "gave_up" and written is None

    def test_message_in_progress_is_busy(self):
        from datetime import datetime, timedelta, timezone
        started = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc) - timedelta(minutes=2)
        state, written, _ = self._begin({"tries": 1, "processingAt": started})
        assert state == "busy" and written is None

    def test_abandoned_message_is_taken_over_after_the_lease(self):
        from datetime import datetime, timedelta, timezone
        started = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc) - timedelta(minutes=11)
        state, written, _ = self._begin({"tries": 1, "processingAt": started})
        assert state == "process" and written["tries"] == 2

    def test_recording_an_outcome_clears_the_in_progress_marker(self):
        import service.firestore_client as fc
        with patch("service.firestore_client.get_firestore_client") as mock_client:
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            fc.record_mail_outcome("m1", "s@example.com", "graded")
            written = mock_db.collection.return_value.document.return_value.set.call_args[0][0]
        assert written["processingAt"] is fc.firestore.DELETE_FIELD


class TestCheckRateLimits:
    """Counter documents per key and time window, shared by every instance."""

    @staticmethod
    def _check(limits, counts_by_prefix):
        """Run check_rate_limits; counts_by_prefix: doc-id prefix -> stored count."""
        from datetime import datetime, timezone
        import service.firestore_client as fc
        now = datetime(2026, 12, 1, 12, 0, 30, tzinfo=timezone.utc)
        refs, writes = {}, []

        def document(doc_id):
            if doc_id not in refs:
                ref = MagicMock()
                ref.id = doc_id
                count = next((c for p, c in counts_by_prefix.items() if doc_id.startswith(p)), None)
                snap = MagicMock()
                snap.exists = count is not None
                snap.to_dict.return_value = {"count": count}
                ref.get.return_value = snap
                refs[doc_id] = ref
            return refs[doc_id]

        with patch("service.firestore_client.get_firestore_client") as mock_client, \
             patch("service.firestore_client.firestore.transactional", lambda f: f):
            mock_db = MagicMock()
            mock_client.return_value = mock_db
            mock_db.collection.return_value.document.side_effect = document
            mock_db.transaction.return_value.set.side_effect = (
                lambda ref, data: writes.append((ref.id, data)))
            result = fc.check_rate_limits(limits, now=now)
            mock_db.collection.assert_called_with("rate_limits")
        return result, writes, now

    def test_under_the_limit_every_counter_is_incremented(self):
        limits = [("a", "k1", 5, 60), ("b", "k2", 10, 3600)]
        result, writes, _ = self._check(limits, {"a_": 4, "b_": 0})
        assert result is None
        assert [data["count"] for _id, data in writes] == [5, 1]

    def test_first_request_creates_the_counters(self):
        result, writes, _ = self._check([("a", "k1", 1, 60)], {})
        assert result is None
        assert writes[0][1]["count"] == 1

    def test_full_counter_blocks_and_nothing_is_incremented(self):
        limits = [("a", "k1", 5, 60), ("b", "k2", 10, 3600)]
        result, writes, _ = self._check(limits, {"a_": 1, "b_": 10})
        assert result == ("b", 3600 - 30)   # 12:00:30 -> window ends 13:00:00
        assert writes == []

    def test_wait_time_is_until_the_window_ends(self):
        result, _, _ = self._check([("a", "k1", 1, 60)], {"a_": 1})
        assert result == ("a", 30)

    def test_keys_are_hashed_not_stored(self):
        result, writes, _ = self._check([("magic_email_minute", "person@example.com", 1, 60)], {})
        doc_id, data = writes[0]
        assert "person" not in doc_id and "@" not in doc_id and "/" not in doc_id
        assert "person@example.com" not in str(data)

    def test_different_keys_and_windows_use_different_documents(self):
        _, w1, _ = self._check([("a", "k1", 5, 60)], {})
        _, w2, _ = self._check([("a", "k2", 5, 60)], {})
        _, w3, _ = self._check([("a", "k1", 5, 3600)], {})
        assert len({w1[0][0], w2[0][0], w3[0][0]}) == 3

    def test_counter_carries_an_expiry_for_ttl_cleanup(self):
        from datetime import datetime, timedelta, timezone
        _, writes, now = self._check([("a", "k1", 5, 60)], {})
        expire = writes[0][1]["expireAt"]
        window_end = datetime(2026, 12, 1, 12, 1, tzinfo=timezone.utc)
        assert expire == window_end + timedelta(hours=1)
