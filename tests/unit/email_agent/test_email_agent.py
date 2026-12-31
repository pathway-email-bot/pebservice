"""
Unit tests for service/email_agent/email_agent.py.

Tests data models and the _thread_to_text helper. LLM calls are not tested
here (those would be integration tests).
"""

import pytest

from service.email_agent.email_agent import (
    EmailMessage,
    RubricScoreResult,
    GradingResult,
    EvaluationAndReply,
    _thread_to_text,
)


class TestEmailMessage:
    def test_creation(self):
        msg = EmailMessage(sender="test@example.com", subject="Hello", body="Hi there")
        assert msg.sender == "test@example.com"
        assert msg.subject == "Hello"
        assert msg.body == "Hi there"

    def test_frozen(self):
        msg = EmailMessage(sender="a", subject="b", body="c")
        with pytest.raises(AttributeError):
            msg.sender = "changed"


class TestRubricScoreResult:
    def test_creation(self):
        score = RubricScoreResult(name="Tone", score=4, max_score=5)
        assert score.name == "Tone"
        assert score.score == 4
        assert score.max_score == 5


class TestGradingResult:
    def test_creation(self):
        scores = [
            RubricScoreResult(name="Tone", score=4, max_score=5),
            RubricScoreResult(name="Clarity", score=3, max_score=5),
        ]
        result = GradingResult(
            scenario_name="test",
            scores=scores,
            total_score=7,
            max_total_score=10,
            overall_comment="Good work",
            revision_example="Better version",
            model_info={"model_name": "gpt-4o"},
            raw_json={"scores": []},
        )
        assert result.total_score == 7
        assert result.max_total_score == 10
        assert len(result.scores) == 2


class TestEvaluationAndReply:
    def test_creation(self):
        grading = GradingResult(
            scenario_name="test",
            scores=[],
            total_score=0,
            max_total_score=0,
            overall_comment="",
            revision_example="",
            model_info={},
            raw_json={},
        )
        result = EvaluationAndReply(grading=grading, counterpart_reply="Thank you")
        assert result.counterpart_reply == "Thank you"
        assert result.grading.scenario_name == "test"


class TestThreadToText:
    def test_empty_thread(self):
        assert _thread_to_text([]) == "(no prior emails yet)"

    def test_single_message(self):
        msg = EmailMessage(sender="Alice", subject="Test", body="Hello!")
        result = _thread_to_text([msg])
        assert "Message 1" in result
        assert "Alice" in result
        assert "Hello!" in result

    def test_multiple_messages(self):
        msgs = [
            EmailMessage(sender="Alice", subject="First", body="Hello"),
            EmailMessage(sender="Bob", subject="Re: First", body="Hi back"),
        ]
        result = _thread_to_text(msgs)
        assert "Message 1" in result
        assert "Message 2" in result
        assert "Alice" in result
        assert "Bob" in result


class TestParseGradingOutput:
    """The grading model's answer is read tolerantly and held to the rubric."""

    @staticmethod
    def _rubric():
        from service.email_agent.rubric import RubricItem
        return [RubricItem(name="Tone & respect", description="d", max_score=5),
                RubricItem(name="Subject line", description="d", max_score=5)]

    @staticmethod
    def _parse(raw, rubric):
        from service.email_agent.email_agent import parse_grading_output
        return parse_grading_output(raw, rubric)

    GOOD = ('{"scores": [{"name": "Tone & respect", "score": 4, "max_score": 5, "justification": " ok "},'
            ' {"name": "Subject line", "score": 5, "max_score": 5}], "overall_comment": "Nice"}')

    def test_plain_json(self):
        data, scores = self._parse(self.GOOD, self._rubric())
        assert [(s.name, s.score, s.max_score) for s in scores] == [("Tone & respect", 4, 5), ("Subject line", 5, 5)]
        assert scores[0].justification == "ok"
        assert data["overall_comment"] == "Nice"

    def test_code_fence_and_surrounding_text(self):
        raw = "Here is the grade:\n```json\n" + self.GOOD + "\n```\nThanks."
        _, scores = self._parse(raw, self._rubric())
        assert len(scores) == 2

    def test_scores_as_strings_and_floats(self):
        raw = '{"scores": [{"name": "Tone & respect", "score": "4"}, {"name": "Subject line", "score": 3.0}]}'
        _, scores = self._parse(raw, self._rubric())
        assert [s.score for s in scores] == [4, 3]

    def test_scores_are_held_within_the_rubric_maximum(self):
        raw = ('{"scores": [{"name": "Tone & respect", "score": 9, "max_score": 10},'
               ' {"name": "Subject line", "score": -2, "max_score": 5}]}')
        _, scores = self._parse(raw, self._rubric())
        assert [(s.score, s.max_score) for s in scores] == [(5, 5), (0, 5)]

    def test_unreadable_item_is_skipped_not_fatal(self):
        raw = '{"scores": [{"name": "Tone & respect", "score": "n/a"}, {"name": "Subject line", "score": 5}]}'
        _, scores = self._parse(raw, self._rubric())
        assert [s.name for s in scores] == ["Subject line"]

    @pytest.mark.parametrize("raw", ["", "I cannot grade this.", "{not json}", '{"overall_comment": "x"}',
                                      '{"scores": []}', '{"scores": [{"name": "x", "score": "bad"}]}'])
    def test_nothing_usable_raises_value_error(self, raw):
        with pytest.raises(ValueError):
            self._parse(raw, self._rubric())


class TestEvaluateAndRespondKeepsGrade:
    def test_reply_failure_keeps_the_grade(self):
        from unittest.mock import MagicMock
        from service.email_agent.email_agent import EmailAgent, EmailMessage
        agent = EmailAgent.__new__(EmailAgent)
        grading = MagicMock()
        agent.grade_student_email = MagicMock(return_value=grading)
        agent.reply_as_counterpart = MagicMock(side_effect=RuntimeError("model down"))
        result = agent.evaluate_and_respond(
            prior_thread=[], student_email=EmailMessage(sender="s", subject="x", body="b"), rubric=[])
        assert result.grading is grading
        assert result.counterpart_reply == ""
