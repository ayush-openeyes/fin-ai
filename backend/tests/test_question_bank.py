"""HR's interview question bank (0007447): HR admins manage it, recruiters and
hiring managers read it, interviewers have no access; and the three question
modes (default / custom / mixed) drive the AI interview."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.api import deps, hiring_ownership, interview as interview_api, telephonic as telephonic_api
from app.config import settings
from app.database import get_db
from app.main import app
from app.models import HIRING_MANAGER, HR_ADMIN, INTERVIEWER, RECRUITER, User
from app.services import email_service, interview_opening as op, interview_scheduling, interview_service, interview_transcript

URL = "/api/v1/recruitment/question-bank"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'qb.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    who = {"user": User(id="hr1", email="hr@example.com", role=HR_ADMIN, name="HR")}
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[deps.get_current_user] = lambda: who["user"]
    try:
        from app.rate_limit import limiter
        limiter.reset()
    except Exception:
        pass
    monkeypatch.setattr(hiring_ownership, "HIRING_EDITS_IN_FINAI", True)
    monkeypatch.setattr(telephonic_api.global_memory, "upsert_role", lambda *a, **k: {})
    monkeypatch.setattr(interview_api.orchestrator, "end_session", lambda *a, **k: None)
    monkeypatch.setattr(interview_scheduling, "create_calendar_event", lambda **kw: {"status": "skipped"})
    monkeypatch.setattr(email_service, "send_invite_email", lambda *a, **k: True)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.example.test")
    s = Session()
    job = models.Role(id=str(uuid.uuid4()), title="QA Engineer", jd_text="Selenium", status="open")
    other = models.Role(id=str(uuid.uuid4()), title="Data Analyst", status="open")
    cand = models.Candidate(id=str(uuid.uuid4()), name="Riya Popat", email="riya@example.com")
    s.add_all([job, other, cand]); s.flush()
    appl = models.Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=job.id, stage="SHORTLISTED")
    s.add(appl); s.commit(); s.close()

    def as_role(role):
        who["user"] = User(id=f"u-{role}", email=f"{role}@example.com", role=role, name=role)

    yield {"c": TestClient(app), "Session": Session, "job": job.id, "other": other.id, "app": appl.id, "as_role": as_role}
    app.dependency_overrides.clear()


def test_hr_admin_adds_edits_disables_and_deletes(env):
    c = env["c"]
    r = c.post(URL, json={"text": "  Why   do you want this role? ", "interview_type": "hr", "role_id": env["job"]})
    assert r.status_code == 201, r.text
    q = r.json()
    assert (q["text"], q["interview_type"], q["role_title"], q["active"], q["created_by"]) == (
        "Why do you want this role?", "hr", "QA Engineer", True, "hr@example.com")
    general = c.post(URL, json={"text": "What is your notice period?"}).json()  # every job, type general
    c.post(URL, json={"text": "Explain a SQL join.", "interview_type": "technical", "role_id": env["other"]})

    # Job filter: this job's questions plus those for every job.
    listed = c.get(URL, params={"role_id": env["job"]}).json()
    assert [x["text"] for x in listed["questions"]] == ["Why do you want this role?", "What is your notice period?"]
    assert listed["can_manage"] is True and "technical" in listed["types"]
    assert [x["text"] for x in c.get(URL, params={"interview_type": "technical"}).json()["questions"]] == ["Explain a SQL join."]

    # Edit and disable; disabled ones are hidden unless asked for.
    r = c.patch(f"{URL}/{q['id']}", json={"text": "Why do you want to join us?", "active": False})
    assert r.status_code == 200 and r.json()["active"] is False and r.json()["text"] == "Why do you want to join us?"
    assert q["id"] not in [x["id"] for x in c.get(URL).json()["questions"]]
    assert q["id"] in [x["id"] for x in c.get(URL, params={"include_inactive": True}).json()["questions"]]
    r = c.patch(f"{URL}/{q['id']}", json={"clear_role": True, "interview_type": "behavioral"})
    assert r.json()["role_id"] is None and r.json()["interview_type"] == "behavioral"

    assert c.delete(f"{URL}/{general['id']}").json() == {"deleted": True}
    assert c.delete(f"{URL}/{general['id']}").status_code == 404
    # Validation.
    assert c.post(URL, json={"text": "Q?", "interview_type": "astrology"}).status_code == 422
    assert c.post(URL, json={"text": "A fine question?", "role_id": "no-such-job"}).status_code == 400


@pytest.mark.parametrize("role", [RECRUITER, HIRING_MANAGER])
def test_recruiters_and_hiring_managers_view_only(env, role):
    c = env["c"]
    q = c.post(URL, json={"text": "What is your notice period?"}).json()
    env["as_role"](role)
    body = c.get(URL).json()
    assert [x["text"] for x in body["questions"]] == ["What is your notice period?"] and body["can_manage"] is False
    assert c.post(URL, json={"text": "Another question?"}).status_code == 403
    assert c.patch(f"{URL}/{q['id']}", json={"active": False}).status_code == 403
    assert c.delete(f"{URL}/{q['id']}").status_code == 403


def test_interviewers_have_no_access(env):
    env["as_role"](INTERVIEWER)
    assert env["c"].get(URL).status_code == 403


def _schedule(env, **extra):
    r = env["c"].post(f"/api/v1/recruitment/applications/{env['app']}/interviews", json={
        "mode": "ai_screening", "scheduled_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        "duration_minutes": 30, **extra})
    return r


def _run(env, monkeypatch, iv, answers):
    """Drive the interview through the API; returns what the interviewer said."""
    sid = iv["screening_session_id"]
    greeting = op.greeting("Riya")
    s = env["Session"]()
    interview_transcript.record_start(s, sid, greeting)
    s.close()
    llm = []
    monkeypatch.setattr(interview_service, "generate_json",
                        lambda p, sys: llm.append(p) or {"question": "AI question?", "is_final": False})
    h = [{"role": "interviewer", "text": greeting}]
    said = []
    for a in answers:
        h.append({"role": "candidate", "text": a})
        r = env["c"].post("/api/v1/interview/turn", json={"history": h, "session_id": sid}).json()
        said.append((r["question"], r["is_final"]))
        h.append({"role": "interviewer", "text": r["question"]})
    return said, llm


def test_question_modes_drive_the_interview(env, monkeypatch):
    qs = ["Why do you want to join us?", "What is your notice period?"]
    answers = ["good", "yes", "I am Riya", "Growth", "30 days"]

    # Custom: HR's questions only, then a polite close; the AI never asks.
    r = _schedule(env, question_mode="custom", custom_questions=qs)
    assert r.status_code == 200, r.text
    iv = r.json()["interview"]
    assert iv["question_mode"] == "custom" and iv["custom_questions"] == qs
    said, llm = _run(env, monkeypatch, iv, answers)
    assert said == [(op.READY, False), (op.INTRO, False), (qs[0], False), (qs[1], False), (op.CUSTOM_CLOSING, True)]
    assert llm == []

    # Mixed: HR's questions, then the AI's own.
    iv = _schedule(env, question_mode="mixed", custom_questions=qs).json()["interview"]
    said, llm = _run(env, monkeypatch, iv, answers)
    assert [q for q, _ in said] == [op.READY, op.INTRO, qs[0], qs[1], "AI question?"] and len(llm) == 1

    # Default: the AI's own questions only, even if questions were sent.
    iv = _schedule(env, question_mode="default", custom_questions=qs).json()["interview"]
    assert iv["question_mode"] == "default" and iv["custom_questions"] == []
    said, llm = _run(env, monkeypatch, iv, answers[:3])
    assert [q for q, _ in said] == [op.READY, op.INTRO, "AI question?"]

    # Custom or Mixed without questions is refused; no mode given keeps the old rule.
    assert _schedule(env, question_mode="custom").status_code == 400
    assert _schedule(env, question_mode="mixed", custom_questions=[]).status_code == 400
    assert _schedule(env, custom_questions=qs).json()["interview"]["question_mode"] == "mixed"
    assert _schedule(env).json()["interview"]["question_mode"] == "default"
