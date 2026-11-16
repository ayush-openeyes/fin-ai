"""The fixed, polite opening of an AI screening interview.

Interviews used to open straight on a resume question. Now the interviewer
always starts with the same welcome, and only then does the LLM take over:

1. "Hello <name>! How are you doing today?"           (screening/start)
2. "I hope you're doing well. Are you ready to start the interview?"
   (a "not yet" gets one "take your time" before carrying on)
3. "Great! Let's begin with a brief introduction about yourself."
4. LLM questions, starting from the introduction and the resume.

The two small-talk answers are not interview answers: they never count
toward the question limit, the "Question N" display or the question count.
An interview that began with an older greeting keeps its old behaviour.
"""
import re
from typing import Dict, List, Optional

GREETING_END = "How are you doing today?"
READY = "I hope you're doing well. Are you ready to start the interview?"
NOT_READY = "No problem, take your time. Just let me know when you're ready to begin."
INTRO = "Great! Let's begin with a brief introduction about yourself."

_NOT_READY_HINTS = (
    "not ready", "not yet", "give me a", "please wait", "wait a", "one minute", "a minute",
    "a moment", "one moment", "hold on", "one sec", "a sec",
)

Turn = Dict[str, str]


def greeting(candidate_name: Optional[str] = None) -> str:
    first = (candidate_name or "").strip().split(" ")[0].strip(" ,.")
    return f"Hello {first}! {GREETING_END}" if first.isalpha() else f"Hello! {GREETING_END}"


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _questions(history: List[Turn]) -> List[str]:
    return [_norm(t.get("text", "")) for t in history if t.get("role") == "interviewer"]


def uses_opening(history: List[Turn]) -> bool:
    """Whether this interview began with the scripted greeting."""
    asked = _questions(history)
    return bool(asked) and asked[0].startswith("Hello") and asked[0].endswith(GREETING_END)


def _not_ready(answer: str) -> bool:
    """"Not yet" / "give me a minute" / a bare "no". "No, I'm ready" is ready."""
    text = _norm(answer).lower()
    if any(hint in text for hint in _NOT_READY_HINTS):
        return True
    return bool(re.match(r"(no|nope|nah)\b", text)) and "ready" not in text


def next_line(history: List[Turn]) -> Optional[str]:
    """The scripted line to say next, or None once the LLM takes over."""
    if not uses_opening(history):
        return None
    asked = _questions(history)
    if INTRO in asked:
        return None
    last_answer = next((t.get("text", "") for t in reversed(history) if t.get("role") == "candidate"), "")
    if asked[-1] == _norm(READY) and _not_ready(last_answer) and _norm(NOT_READY) not in asked:
        return NOT_READY
    if _norm(READY) in asked:
        return INTRO
    return READY


def counted_answers(history: List[Turn]) -> int:
    """Candidate answers that count as interview answers: everything from the
    self-introduction on (all answers for an interview without the opening)."""
    if not uses_opening(history):
        return sum(1 for t in history if t.get("role") == "candidate")
    seen_intro = False
    count = 0
    for turn in history:
        if turn.get("role") == "interviewer" and _norm(turn.get("text", "")) == INTRO:
            seen_intro = True
        elif seen_intro and turn.get("role") == "candidate":
            count += 1
    return count


def custom_next(history: List[Turn], questions: Optional[List[str]]) -> Optional[str]:
    """HR's next question not asked yet, once the welcome is over: they are
    asked word for word and in order before the AI's own questions. None when
    all have been asked (or there are none)."""
    if not questions or next_line(history) is not None:
        return None
    if uses_opening(history) and INTRO not in _questions(history):
        return None
    asked = set(_questions(history))
    for question in questions:
        # Every interviewer line passes the output guardrail before it is
        # spoken and recorded; a question it redacted (a long number, say)
        # must still count as asked, or it would be repeated forever.
        if _norm(question) not in asked and _norm(_spoken(question)) not in asked:
            return question
    return None


def _spoken(text: str) -> str:
    from .guardrails import check_output

    return check_output(text).text


CUSTOM_CLOSING = (
    "Thank you, those are all my questions. The hiring team will review your answers "
    "and get back to you soon. Have a great day!"
)


def custom_done(history: List[Turn], questions: Optional[List[str]]) -> bool:
    """Custom-only interviews end once HR's last question has been answered."""
    if not questions or next_line(history) is not None:
        return False
    if uses_opening(history) and INTRO not in _questions(history):
        return False
    return custom_next(history, questions) is None and bool(history) and history[-1].get("role") == "candidate"
