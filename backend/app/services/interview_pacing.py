"""Time-based pacing for scheduled AI interviews.

A Recruitment interview scheduled for N minutes used to end after a fixed
5-6 answers (the client's max_turns) no matter how long it was booked for.
When the session belongs to an Interview with a duration, the interviewer
now keeps asking until that time is used: the turn count no longer ends it,
the clock does. Sessions with no scheduled duration keep the turn limit.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from .. import models

# Close the interview once this little time is left, so the goodbye lands
# inside the booked slot rather than after it.
WRAP_UP_SECONDS = 90
# The interviewer may choose to close on its own (natural end of a topic)
# only within this last stretch; earlier, its is_final is ignored.
CLOSING_WINDOW_SECONDS = 180
# Safety net for a runaway session (clock skew, a stuck client).
MAX_TIMED_ANSWERS = 40

TimeBudget = Dict[str, Any]  # {"duration_minutes": int, "remaining_seconds": float}


def time_budget(db: Session, session_id: Optional[str]) -> Optional[TimeBudget]:
    """The booked duration and time left for this session's interview, or
    None when it has no scheduled duration or hasn't started yet."""
    if not session_id:
        return None
    session = db.get(models.ScreeningSession, session_id)
    if not session or not session.started_at:
        return None
    iv = (
        db.query(models.Interview)
        .filter(models.Interview.screening_session_id == session_id, models.Interview.duration_minutes.isnot(None))
        .order_by(models.Interview.created_at.desc())
        .first()
    )
    duration = iv.duration_minutes if iv and iv.duration_minutes else session.duration_minutes
    if not duration or duration <= 0:
        return None
    started = session.started_at
    if started.tzinfo is None:  # SQLite hands back naive datetimes
        started = started.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    return {
        "duration_minutes": int(duration),
        "remaining_seconds": max(0.0, duration * 60 - elapsed),
    }


def must_close(budget: TimeBudget, candidate_turns: int) -> bool:
    return budget["remaining_seconds"] <= WRAP_UP_SECONDS or candidate_turns >= MAX_TIMED_ANSWERS


def may_close(budget: TimeBudget) -> bool:
    return budget["remaining_seconds"] <= CLOSING_WINDOW_SECONDS


def pacing_rule(budget: TimeBudget, candidate_turns: int, close_instruction: str) -> str:
    """The prompt line that replaces "wrap up after N questions"."""
    if must_close(budget, candidate_turns):
        return f"- The scheduled time is up. {close_instruction}"
    minutes_left = max(1, round(budget["remaining_seconds"] / 60))
    rule = (
        f"- This interview is scheduled for {budget['duration_minutes']} minutes and about {minutes_left} minute(s) remain. "
        "Do NOT wrap up or say goodbye yet: keep the interview going with a new relevant question every turn. "
        "When a topic is covered, move to another one from the job description and resume (technical depth, specific projects, "
        "problem-solving or scenario questions, tools, teamwork and behavioural questions) instead of repeating yourself."
    )
    if may_close(budget):
        rule += f" Time is nearly up: if the current topic has reached a natural end, you may close now. {close_instruction}"
    return rule


def custom_questions(db: Session, session_id: Optional[str]) -> list:
    """HR's own questions for this session's interview (asked after the
    introduction), or [] when there are none."""
    if not session_id:
        return []
    iv = (
        db.query(models.Interview)
        .filter(models.Interview.screening_session_id == session_id, models.Interview.custom_questions.isnot(None))
        .order_by(models.Interview.created_at.desc())
        .first()
    )
    questions = iv.custom_questions if iv and iv.custom_questions else None
    if questions is None:
        session = db.get(models.ScreeningSession, session_id)
        questions = session.custom_questions if session else None
    return [q for q in (questions or []) if isinstance(q, str) and q.strip()]


def question_mode(db: Session, session_id: Optional[str]) -> str:
    """default | custom | mixed for this session's interview."""
    if not session_id:
        return "default"
    iv = (
        db.query(models.Interview)
        .filter(models.Interview.screening_session_id == session_id)
        .order_by(models.Interview.created_at.desc())
        .first()
    )
    if iv and iv.question_mode:
        return iv.question_mode
    session = db.get(models.ScreeningSession, session_id)
    if session and session.question_mode:
        return session.question_mode
    return "mixed" if custom_questions(db, session_id) else "default"
