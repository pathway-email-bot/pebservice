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
