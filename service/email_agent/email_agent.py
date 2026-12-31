from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableSequence
from langchain_openai import ChatOpenAI

from .scenario_models import Scenario
from .rubric import GLOBAL_RUBRIC, RubricItem

logger = logging.getLogger(__name__)

try:
    from ..logging_utils import log_function
except (ImportError, ValueError):
    # Fallback: when email_agent is imported as a top-level package (e.g. local test scripts)
    import functools
    def log_function(func):
        """No-op fallback when logging_utils is not available."""
        return func


# ----------------- Data models -----------------


@dataclass(frozen=True)
class EmailMessage:
    sender: str
    subject: str
    body: str


@dataclass(frozen=True)
class RubricScoreResult:
    name: str
    score: int
    max_score: int
    justification: str = ""


@dataclass(frozen=True)
class GradingResult:
    scenario_name: str
    scores: List[RubricScoreResult]
    total_score: int
    max_total_score: int
    overall_comment: str
    revision_example: str
    model_info: Dict[str, Any]
    raw_json: Dict[str, Any]


@dataclass(frozen=True)
class EvaluationAndReply:
    grading: GradingResult
    counterpart_reply: str


# ----------------- Helpers & prompts -----------------

# (Keeping prompts as they were)
BASE_SYSTEM_PROMPT = (
    "You are part of an email etiquette training simulator for students in the "
    "BYU-Pathway Worldwide program.\n"
    "Most learners are from developing countries and are non-native English speakers.\n"
    "They are preparing for remote work with employers in other countries.\n"
    "Your job is to model and support clear, respectful, and professional email "
    "communication in a global workplace.\n"
    "Always:\n"
    "- Use clear, simple English (CEFR B1–B2 level).\n"
    "- Avoid slang, idioms, or cultural references that may be confusing.\n"
    "- Show how to be respectful but also confident and responsible.\n"
)


def parse_grading_output(raw_output: str, rubric: Sequence[RubricItem]):
    """Turn the grading model's answer into (data, scores).

    Accepts what models actually send: JSON wrapped in a code fence or in a
    sentence, scores as "4" or 4.0. Each score is held within 0..max, and the
    maximum comes from the rubric when the item is a rubric item, so a stray
    number from the model cannot change what an email is scored out of.

    Raises ValueError when there is nothing usable, so the caller can retry.
    """
    text = (raw_output or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in grading output")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        raise ValueError(f"grading output is not valid JSON: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("scores"), list):
        raise ValueError("grading output has no 'scores' list")

    rubric_max = {item.name.strip().lower(): item.max_score for item in rubric}
    scores: List[RubricScoreResult] = []
    for item in data["scores"]:
        try:
            name = str(item["name"]).strip()
            score = int(round(float(item["score"])))
            fallback_max = int(round(float(item.get("max_score", 5))))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue  # skip an unreadable line; keep the rest
        max_score = rubric_max.get(name.lower(), fallback_max)
        scores.append(
            RubricScoreResult(
                name=name,
                score=max(0, min(score, max_score)),
                max_score=max_score,
                justification=str(item.get("justification") or "").strip(),
            )
        )
    if not scores:
        raise ValueError("grading output has no readable scores")
    return data, scores


def _thread_to_text(thread: Sequence[EmailMessage]) -> str:
    if not thread:
        return "(no prior emails yet)"
    lines: list[str] = []
    for idx, message in enumerate(thread, start=1):
        header = f"Message {idx} — From: {message.sender} | Subject: {message.subject}".strip()
        body = message.body.strip()
        lines.append(f"{header}\n{body}\n")
    return "\n".join(lines).strip()

# ... (Templates unchanged) ...
COUNTERPART_PROMPT_TEMPLATE = """
{system_prompt}

LEARNER & CONTEXT:
- Program: BYU-Pathway Worldwide
- Learner background: Most learners are from developing countries, improving their earning
  ability through remote work, and are non-native English speakers.
- English level: intermediate
- Remote work context: The student may have unstable internet and power but is trying to be
  professional and reliable.
- Typical employer region: US-based employer in a different time zone

SCENARIO:
- Name: {scenario_name}
- Environment: {environment}
- You are role-playing as: {counterpart_role}

What the student is expected to do in this assignment:
{student_task}

How you (the counterpart) should sound:
{counterpart_style}

Your job:
- Write a realistic email from the counterpart to the student in a REMOTE WORK situation.
- This email will usually be the first email in the thread.
- Use clear, professional English that is easy for an intermediate learner to understand.
- Avoid slang, idioms, or heavy cultural references.
- 1–3 short paragraphs is enough.

Operator instructions:
{instructions}

Draft the full counterpart email below as plain text.
Do not explain your reasoning, only output the email body.
"""


COUNTERPART_REPLY_TEMPLATE = """
{system_prompt}

LEARNER & CONTEXT:
- Program: BYU-Pathway Worldwide
- Learner background: Most learners are from developing countries, improving their earning
  ability through remote work, and are non-native English speakers.
- English level: intermediate
- Remote work context: The student may have unstable internet and power but is trying to be
  professional and reliable.
- Typical employer region: US-based employer in a different time zone

SCENARIO:
- Name: {scenario_name}
- Environment: {environment}
- You are role-playing as: {counterpart_role}

What you (the counterpart) know about the situation before reading the student's email:
{counterpart_context}

How you (the counterpart) should sound:
{counterpart_style}

Email thread so far (newest last):
{email_thread}

You have just received the student's email above.
Write a realistic reply from the counterpart (manager, client, etc.) to the student.

Guidelines:
- Respond in a calm, professional tone.
- Acknowledge what the student said.
- Confirm any decisions, next steps, or expectations.
- Use clear, simple English.
- Keep it 1–3 short paragraphs.

Operator instructions:
{instructions}

Draft the full counterpart reply below as plain text.
Do not explain your reasoning, only output the email body.
"""


GRADING_JSON_TEMPLATE = """
{system_prompt}

You are grading a student's email for a remote-work email etiquette assignment.

LEARNER & CONTEXT:
- Program: BYU-Pathway Worldwide
- Learner background: Most learners are from developing countries, improving their earning
  ability through remote work, and are non-native English speakers.
- English level: intermediate
- Remote work context: The student may have unstable internet and power but is trying to be
  professional and reliable.
- Typical employer region: US-based employer in a different time zone

SCENARIO:
- Name: {scenario_name}
- Environment: {environment}
- Counterpart role: {counterpart_role}

What the student was asked to do:
{student_task}

Grading focus for this scenario:
{grading_focus}

Here is the email thread the student is responding to (newest last):
{email_thread}

Here is the student's email to grade:
{student_email}

RUBRIC:
{rubric_text}

Return your feedback as a single JSON object with this structure:

{{
  "scores": [
    {{"name": "<rubric item name>", "score": 1-5, "max_score": 5, "justification": "<1 sentence explaining why you gave this score>"}},
    ...
  ],
  "overall_comment": "<3-6 sentences of feedback in simple, kind English>",
  "revision_example": "<a revised version of the student's email that would score 100%. Keep it realistic and natural.>"
}}

Important:
- Do NOT include any text before or after the JSON.
- Do NOT wrap the JSON in backticks or say 'Here is the JSON'.
- Only output valid JSON.
"""


# ----------------- EmailAgent -----------------


class EmailAgent:
    def __init__(
        self,
        *,
        model: str = "gpt-4.1",
        temperature: float = 0.2,
        base_url: str | None = None,
        scenario: Scenario,
        api_key: str | None = None,
    ) -> None:
        self.scenario = scenario

        llm_kwargs: Dict[str, Any] = {"model": model, "temperature": temperature}
        if base_url is not None:
            llm_kwargs["base_url"] = base_url
        if api_key:
            llm_kwargs["api_key"] = api_key

        self._llm = ChatOpenAI(**llm_kwargs)

        # Build prompt chains
        self._counterpart_prompt_chain = self._build_chain(
            COUNTERPART_PROMPT_TEMPLATE
        )
        self._counterpart_reply_chain = self._build_chain(
            COUNTERPART_REPLY_TEMPLATE
        )

    def _build_chain(self, template: str) -> RunnableSequence:
        prompt = PromptTemplate.from_template(template)
        return prompt | self._llm | StrOutputParser()

    def _base_payload(self) -> Dict[str, str]:
        s = self.scenario
        return {
            "system_prompt": BASE_SYSTEM_PROMPT,
            "scenario_name": s.name,
            "environment": s.environment,
            "counterpart_role": s.counterpart_role,
            "student_task": s.student_task,
            "counterpart_style": s.counterpart_style,
            "grading_focus": s.grading_focus,
        }

    # ---------- Starter email generation ----------

    @log_function
    def build_starter_thread(self) -> List[EmailMessage]:
        """Create the initial thread (first email from counterpart)."""
        s = self.scenario

        if s.starter_email_body:
            body = s.starter_email_body
        else:
            payload = self._base_payload()
            payload["email_thread"] = _thread_to_text([])
            combined_instructions = (
                (s.counterpart_style or "").strip()
                + "\n\n"
                + (s.starter_email_generation_hint or "").strip()
            ).strip()
            payload["instructions"] = (
                combined_instructions
                or "Write a simple starter email for this scenario."
            )
            body = self._counterpart_prompt_chain.invoke(payload)

        return [
            EmailMessage(
                sender=s.starter_sender_name,
                subject=s.starter_subject,
                body=body,
            )
        ]

    # ---------- Counterpart reply ----------

    @log_function
    def reply_as_counterpart(
        self,
        thread: Sequence[EmailMessage],
        *,
        instructions: str | None = None,
    ) -> str:
        """Generate the AI counterpart's reply to the current email thread."""
        payload = self._base_payload()
        # Use counterpart_context (limited knowledge) instead of student_task
        payload["counterpart_context"] = self.scenario.counterpart_context or ""
        payload["email_thread"] = _thread_to_text(thread)
        payload["instructions"] = (
            instructions.strip()
            if instructions
            else (self.scenario.counterpart_style or "Respond as a professional manager.")
        )
        return self._counterpart_reply_chain.invoke(payload)

    # ---------- Grading ----------

    @log_function
    def grade_student_email(
        self,
        thread: Sequence[EmailMessage],
        student_email: str,
        rubric: Sequence[RubricItem] = GLOBAL_RUBRIC,
        *,
        model_name: str | None = None,
        temperature: float | None = None,
    ) -> GradingResult:
        """Grade a student's email against a rubric and return structured results."""
        s = self.scenario

        rubric_lines = [
            f"- {item.name} (1–{item.max_score}): {item.description}"
            for item in rubric
        ]
        rubric_text = "\n".join(rubric_lines)

        prompt = PromptTemplate(
            template=GRADING_JSON_TEMPLATE,
            input_variables=[
                "system_prompt",
                "scenario_name",
                "environment",
                "counterpart_role",
                "student_task",
                "grading_focus",
                "email_thread",
                "student_email",
                "rubric_text",
            ],
        )

        chain: RunnableSequence = prompt | self._llm | StrOutputParser()

        payload = {
            "system_prompt": BASE_SYSTEM_PROMPT,
            "scenario_name": s.name,
            "environment": s.environment,
            "counterpart_role": s.counterpart_role,
            "student_task": s.student_task,
            "grading_focus": s.grading_focus or "",
            "email_thread": _thread_to_text(thread),
            "student_email": student_email.strip(),
            "rubric_text": rubric_text,
        }

        # One more try if the model's answer cannot be read. Without it a
        # single malformed answer left the student with no grade and no email.
        try:
            data, scores = parse_grading_output(chain.invoke(payload), rubric)
        except ValueError as e:
            logger.warning(f"Grading output unreadable, asking once more: {e}")
            data, scores = parse_grading_output(chain.invoke(payload), rubric)

        total_score = sum(s.score for s in scores)
        max_total_score = sum(s.max_score for s in scores)

        model_info = {
            "model_name": model_name or getattr(self._llm, "model_name", "unknown"),
            "temperature": temperature
            if temperature is not None
            else getattr(self._llm, "temperature", None),
        }

        return GradingResult(
            scenario_name=s.name,
            scores=scores,
            total_score=total_score,
            max_total_score=max_total_score,
            overall_comment=str(data.get("overall_comment") or "").strip(),
            revision_example=str(data.get("revision_example") or "").strip(),
            model_info=model_info,
            raw_json=data,
        )

    # ---------- High-level operation ----------

    @log_function
    def evaluate_and_respond(
        self,
        *,
        prior_thread: Sequence[EmailMessage],
        student_email: EmailMessage,
        rubric: Sequence[RubricItem] = GLOBAL_RUBRIC,
    ) -> EvaluationAndReply:
        """Given prior thread + student's email, return grading + counterpart reply."""
        # Note: We assume logging is configured by the caller (main.py)
        
        grading = self.grade_student_email(
            thread=prior_thread,
            student_email=student_email.body,
            rubric=rubric,
        )

        full_thread = list(prior_thread) + [student_email]
        # The grade is already made. If the in-character reply fails, keep the
        # grade and send the feedback without it, instead of losing both.
        try:
            counterpart_reply = self.reply_as_counterpart(full_thread)
        except Exception as e:
            logger.error(f"Counterpart reply failed; keeping the grade: {e}", exc_info=True)
            counterpart_reply = ""

        return EvaluationAndReply(
            grading=grading,
            counterpart_reply=counterpart_reply,
        )
