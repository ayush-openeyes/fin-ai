"""A scheduled AI interview runs for its booked duration
(services/interview_pacing.py) instead of ending after a fixed 5-6 answers;
sessions with no scheduled duration keep the turn limit."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.api import interview as interview_api
from app.database import Base, get_db
from app.services import interview_pacing, interview_service, llm_stream


@pytest.fixture
def db_factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    engine.dispose()


def make_interview(db, duration=30, started_minutes_ago=5, transcript=None):
    job_id = str(uuid.uuid4())
    job = models.Role(id=job_id, title=f"Backend Engineer {job_id[:8]}", jd_text="Python, FastAPI", status="open")
    cand = models.Candidate(id=str(uuid.uuid4()), name="Test Candidate", email="cand@example.com")
    appl = models.Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=job.id, stage="SHORTLISTED")
    started = datetime.now(timezone.utc) - timedelta(minutes=started_minutes_ago) if started_minutes_ago is not None else None
    session = models.ScreeningSession(
        id=str(uuid.uuid4()), email=cand.email, role_title=job.title, status="in_progress",
        started_at=started, transcript=transcript,
    )
    db.add_all([job, cand, appl, session])
    db.flush()
    db.add(models.Interview(
        id=str(uuid.uuid4()), application_id=appl.id, candidate_id=cand.id, job_id=job.id,
        mode="ai_screening", duration_minutes=duration, screening_session_id=session.id, status="scheduled",
    ))
    db.commit()
    return session.id


def answers(n):
    hist = []
    for i in range(n):
        hist += [{"role": "interviewer", "text": f"Question {i}?"}, {"role": "candidate", "text": f"Answer {i}."}]
    return hist


def budget(remaining_minutes, duration=30):
    return {"duration_minutes": duration, "remaining_seconds": remaining_minutes * 60}


# ── time_budget ─────────────────────────────────────────────────────────

def test_time_budget_from_the_scheduled_interview(db_factory):
    db = db_factory()
    sid = make_interview(db, duration=30, started_minutes_ago=10)
    b = interview_pacing.time_budget(db, sid)
    assert b["duration_minutes"] == 30
    assert 19 * 60 < b["remaining_seconds"] <= 20 * 60


def test_no_budget_without_a_duration_or_before_the_start(db_factory):
    db = db_factory()
    assert interview_pacing.time_budget(db, None) is None
    assert interview_pacing.time_budget(db, "missing") is None
    assert interview_pacing.time_budget(db, make_interview(db, started_minutes_ago=None)) is None
    assert interview_pacing.time_budget(db, make_interview(db, duration=None)) is None
    plain = models.ScreeningSession(id="plain", email="a@b.c", role_title="x", started_at=datetime.now(timezone.utc))
    db.add(plain)
    db.commit()
    assert interview_pacing.time_budget(db, "plain") is None


def test_budget_never_goes_negative(db_factory):
    db = db_factory()
    sid = make_interview(db, duration=10, started_minutes_ago=45)
    assert interview_pacing.time_budget(db, sid)["remaining_seconds"] == 0.0


# ── JSON turn (HTTP + non-streamed WS) ──────────────────────────────────

def fake_llm(monkeypatch, reply):
    seen = {}

    def gen(prompt, system):
        seen["system"] = system
        return dict(reply)
    monkeypatch.setattr(interview_service, "generate_json", gen)
    return seen


def test_timed_interview_keeps_going_past_the_turn_limit(monkeypatch):
    seen = fake_llm(monkeypatch, {"question": "Thanks, that's all.", "is_final": True})
    r = interview_service.generate_next_turn(answers(8), max_turns=6, time_budget=budget(20))
    assert r["is_final"] is False
    assert "scheduled for 30 minutes" in seen["system"] and "about 20 minute(s) remain" in seen["system"]
    assert "Do NOT wrap up" in seen["system"]


def test_timed_interview_ends_when_time_is_up(monkeypatch):
    seen = fake_llm(monkeypatch, {"question": "What else?", "is_final": False})
    r = interview_service.generate_next_turn(answers(2), max_turns=6, time_budget=budget(1))
    assert r["is_final"] is True and "time is up" in seen["system"]


def test_llm_may_close_in_the_last_minutes(monkeypatch):
    fake_llm(monkeypatch, {"question": "Thank you for your time.", "is_final": True})
    assert interview_service.generate_next_turn(answers(9), time_budget=budget(2.5))["is_final"] is True


def test_safety_cap_on_answers(monkeypatch):
    fake_llm(monkeypatch, {"question": "Next?", "is_final": False})
    r = interview_service.generate_next_turn(answers(interview_pacing.MAX_TIMED_ANSWERS), time_budget=budget(20))
    assert r["is_final"] is True


def test_untimed_interview_keeps_the_turn_limit(monkeypatch):
    seen = fake_llm(monkeypatch, {"question": "Next?", "is_final": False})
    assert interview_service.generate_next_turn(answers(6), max_turns=6)["is_final"] is True
    assert "After the candidate has answered 6 questions, wrap up" in seen["system"]
    assert interview_service.generate_next_turn(answers(3), max_turns=6)["is_final"] is False


# ── Streamed turn ───────────────────────────────────────────────────────

def stream(monkeypatch, pieces, history, **kw):
    seen = {}

    async def fake(prompt, system, timings=None, langfuse_trace_id=None):
        seen["system"] = system
        for p in pieces:
            yield p
    monkeypatch.setattr(llm_stream, "stream_text", fake)
    result = {}

    async def run():
        return [d async for d in interview_service.stream_next_turn(history, result=result, **kw)]
    return "".join(asyncio.run(run())), result, seen


def test_streamed_early_end_marker_is_ignored_mid_interview(monkeypatch):
    text, result, seen = stream(monkeypatch, ["[[END]] Thanks", " for your time."], answers(7), max_turns=6, time_budget=budget(18))
    assert text == "Thanks for your time." and result["is_final"] is False
    # Mid-interview the prompt does not even offer the end marker.
    assert "[[END]]" not in seen["system"] and "18 minute(s) remain" in seen["system"]


def test_streamed_turn_ends_when_time_is_up(monkeypatch):
    _, result, _ = stream(monkeypatch, ["Good. ", "One more?"], answers(3), max_turns=6, time_budget=budget(0.5))
    assert result["is_final"] is True


def test_streamed_untimed_turn_unchanged(monkeypatch):
    _, result, seen = stream(monkeypatch, ["[[END]] Bye."], answers(2), max_turns=6)
    assert result["is_final"] is True
    assert "After the candidate has answered 6 questions, wrap up instead of asking a new question: begin your reply with [[END]]" in seen["system"]


# ── HTTP route end to end ───────────────────────────────────────────────

def test_turn_route_uses_the_booked_duration(db_factory, monkeypatch):
    app = FastAPI()
    app.include_router(interview_api.router, prefix="/api/v1")
    app.state.limiter = interview_api.limiter

    def _db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[get_db] = _db

    history = answers(7)
    db = db_factory()
    sid = make_interview(db, duration=30, started_minutes_ago=8, transcript=history[:-1])
    db.close()
    fake_llm(monkeypatch, {"question": "Tell me about a hard bug you fixed.", "is_final": True})

    r = TestClient(app).post("/api/v1/interview/turn", json={"history": history, "max_turns": 6, "session_id": sid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_final"] is False
    assert body["time_budget"]["duration_minutes"] == 30
    assert 21 * 60 < body["time_budget"]["remaining_seconds"] <= 22 * 60

    db = db_factory()
    assert db.get(models.ScreeningSession, sid).transcript[-1]["text"] == "Tell me about a hard bug you fixed."


def test_turn_route_asks_the_interviews_hr_questions(db_factory, monkeypatch):
    from app.services import interview_opening as op

    app = FastAPI()
    app.include_router(interview_api.router, prefix="/api/v1")
    app.state.limiter = interview_api.limiter

    def _db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[get_db] = _db

    history = [
        {"role": "interviewer", "text": op.greeting("Riya")}, {"role": "candidate", "text": "good"},
        {"role": "interviewer", "text": op.READY}, {"role": "candidate", "text": "yes"},
        {"role": "interviewer", "text": op.INTRO}, {"role": "candidate", "text": "I am Riya"},
    ]
    db = db_factory()
    sid = make_interview(db, duration=30, started_minutes_ago=2, transcript=history[:-1])
    iv = db.query(models.Interview).filter(models.Interview.screening_session_id == sid).one()
    iv.custom_questions = ["What is your notice period?"]
    db.commit()
    db.close()
    fake_llm(monkeypatch, {"question": "LLM?", "is_final": False})

    r = TestClient(app).post("/api/v1/interview/turn", json={"history": history, "session_id": sid})
    assert r.status_code == 200, r.text
    assert r.json()["question"] == "What is your notice period?"


def test_invite_session_without_interview_row_uses_its_own_duration_and_questions(db_factory, monkeypatch):
    """A Screening Agent invite has no Interview row: its session carries the
    booked length and HR's questions, and the interview uses them."""
    from app.services import interview_opening as op

    db = db_factory()
    sid = "invite-" + uuid.uuid4().hex[:8]
    greeting = op.greeting("Riya")
    db.add(models.ScreeningSession(
        id=sid, email="r@x.com", role_title="QA", status="in_progress",
        started_at=datetime.now(timezone.utc) - timedelta(minutes=4),
        transcript=[{"role": "interviewer", "text": greeting}],
        duration_minutes=45, custom_questions=["What is your notice period?"],
    ))
    db.commit()
    b = interview_pacing.time_budget(db, sid)
    assert b["duration_minutes"] == 45 and 40 * 60 < b["remaining_seconds"] <= 41 * 60
    assert interview_pacing.custom_questions(db, sid) == ["What is your notice period?"]
    db.close()

    app = FastAPI()
    app.include_router(interview_api.router, prefix="/api/v1")
    app.state.limiter = interview_api.limiter

    def _db():
        s = db_factory()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = _db
    fake_llm(monkeypatch, {"question": "LLM?", "is_final": False})
    c = TestClient(app)
    h = [{"role": "interviewer", "text": greeting}]
    for answer, want in [("good", op.READY), ("yes", op.INTRO), ("I am Riya", "What is your notice period?"), ("30 days", "LLM?")]:
        h.append({"role": "candidate", "text": answer})
        r = c.post("/api/v1/interview/turn", json={"history": h, "session_id": sid})
        assert r.status_code == 200, r.text
        assert r.json()["question"] == want
        assert r.json()["time_budget"]["duration_minutes"] == 45
        h.append({"role": "interviewer", "text": want})


def test_invite_endpoint_saves_duration_and_questions(db_factory, monkeypatch):
    from app.api import deps, screening as screening_api
    from app.models import HR_ADMIN, User

    app = FastAPI()
    app.include_router(screening_api.router, prefix="/api/v1")

    def _db():
        s = db_factory()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[deps.get_current_user] = lambda: User(id="u1", email="hr@x.com", role=HR_ADMIN, name="HR")
    monkeypatch.setattr(screening_api, "send_invite_email", lambda *a, **k: True)
    r = TestClient(app).post("/api/v1/screening/invite", json={
        "email": "cand@example.com", "role_title": "QA Engineer", "duration_minutes": 45,
        "custom_questions": ["  Why us? ", "Notice period?", "Why us?", ""],
    })
    assert r.status_code == 200, r.text
    s = db_factory().get(models.ScreeningSession, r.json()["session_id"])
    assert s.duration_minutes == 45 and s.custom_questions == ["Why us?", "Notice period?"]
    # Older clients sending neither still work.
    r = TestClient(app).post("/api/v1/screening/invite", json={"email": "c2@example.com", "role_title": "QA"})
    assert r.status_code == 200
    s = db_factory().get(models.ScreeningSession, r.json()["session_id"])
    assert s.duration_minutes is None and not s.custom_questions


def test_mic_report_is_logged_not_stored(capsys):
    app = FastAPI()
    app.include_router(interview_api.router, prefix="/api/v1")
    app.state.limiter = interview_api.limiter
    r = TestClient(app).post("/api/v1/interview/abc-123/mic-report", json={
        "label": "Microphone (Realtek Audio)", "muted": True, "ready_state": "live", "peak": 0.0, "inputs": 2,
        "settings": {"sampleRate": 48000, "autoGainControl": True, "somethingElse": "x"}, "user_agent": "Chrome/130",
    })
    assert r.status_code == 200 and r.json() == {"logged": True}
    out = capsys.readouterr().out
    assert "[mic-report] session=abc-123" in out and "Realtek" in out and "muted=True" in out
    assert "somethingElse" not in out
