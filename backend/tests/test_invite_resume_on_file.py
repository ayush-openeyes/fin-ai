"""An invite sent from Recruitment uses the resume HR already has: the
candidate's interview page says so and the interview starts without an
upload (POST /screening/start with no file). Invites without a stored resume
still ask for one, and an upload always takes precedence."""
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.api import screening
from app.api.recruitment import RESUME_DIR
from app.database import get_db
from app.main import app
from app.models import Application, Candidate, Role, ScreeningSession

PDF = b"%PDF-1.4 stored resume"
UPLOADED = b"%PDF-1.4 uploaded resume"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # RESUME_DIR is relative: keep files in the temp dir
    os.makedirs(RESUME_DIR)
    engine = create_engine(f"sqlite:///{tmp_path / 'inv.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    parsed = []

    def fake_parse(content, role_title, jd_text):
        parsed.append(content)
        return {"questions": [{"text": "Hello, tell me about yourself."}], "resume_profile": {"candidate_name": "Asha"}}

    monkeypatch.setattr(screening, "parse_resume_and_generate_questions", fake_parse)
    monkeypatch.setattr(screening.global_memory, "upsert_role", lambda *a, **k: {})
    monkeypatch.setattr(screening.orchestrator, "start_session", lambda *a, **k: {})

    def _db():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    yield TestClient(app), factory(), parsed
    app.dependency_overrides.clear()
    engine.dispose()


def invite(db, *, resume_path=None, link="application"):
    """A Recruitment invite: a session linked to the candidate's application
    (or to a scheduled interview)."""
    cand = Candidate(id=str(uuid.uuid4()), name="Asha", email=f"a-{uuid.uuid4().hex[:6]}@x.example",
                     resume_file_path=resume_path, resume_filename="asha_cv.pdf" if resume_path else None)
    job = Role(id=str(uuid.uuid4()), title=f"QA Engineer {uuid.uuid4().hex[:4]}", status="open")
    session = ScreeningSession(id=str(uuid.uuid4()), email=cand.email, role_title=job.title, status="invited")
    db.add_all([cand, job, session])
    db.flush()
    application = Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=job.id, stage="SCREENING")
    if link == "application":
        application.screening_session_id = session.id
    db.add(application)
    if link == "interview":
        db.add(models.Interview(id=str(uuid.uuid4()), application_id=application.id, candidate_id=cand.id,
                                job_id=job.id, mode="ai_screening", screening_session_id=session.id))
    db.commit()
    return session.id


def stored_resume(name="cv.pdf", content=PDF):
    path = os.path.join(RESUME_DIR, f"{uuid.uuid4().hex}_{name}")
    with open(path, "wb") as fh:
        fh.write(content)
    return path


def start(c, session_id, upload=None):
    files = {"resume": ("mine.pdf", upload, "application/pdf")} if upload else None
    return c.post("/api/v1/screening/start", data={"role_title": "QA Engineer", "session_id": session_id}, files=files)


@pytest.mark.parametrize("link", ["application", "interview"])
def test_invite_with_a_stored_resume_starts_without_an_upload(env, link):
    c, db, parsed = env
    sid = invite(db, resume_path=stored_resume(), link=link)

    page = c.get(f"/api/v1/screening/session/{sid}").json()
    assert page["resume_on_file"] is True and page["resume_filename"] == "asha_cv.pdf"
    assert "resume_file_path" not in page and RESUME_DIR not in str(page)  # never the file or its location

    res = start(c, sid)
    assert res.status_code == 200, res.text
    assert parsed == [PDF]  # HR's resume was the one parsed
    assert db.get(ScreeningSession, sid).transcript[0]["text"].startswith("Hello")


def test_an_upload_still_takes_precedence(env):
    c, db, parsed = env
    sid = invite(db, resume_path=stored_resume())
    assert start(c, sid, upload=UPLOADED).status_code == 200
    assert parsed == [UPLOADED]


def test_without_a_stored_resume_the_candidate_must_upload(env):
    c, db, parsed = env
    for sid in (invite(db), invite(db, resume_path=os.path.join(RESUME_DIR, "missing.pdf"))):
        page = c.get(f"/api/v1/screening/session/{sid}").json()
        assert page["resume_on_file"] is False and page["resume_filename"] is None
        res = start(c, sid)
        assert res.status_code == 400 and "upload your resume" in res.json()["detail"]
        assert start(c, sid, upload=UPLOADED).status_code == 200
    # No session at all (the self-serve demo) also needs an upload, as before.
    assert c.post("/api/v1/screening/start", data={"role_title": "QA Engineer"}).status_code == 400
    assert parsed == [UPLOADED, UPLOADED]


def test_only_files_in_the_resumes_folder_are_used(env, tmp_path):
    c, db, parsed = env
    outside = tmp_path / "secret.pdf"
    outside.write_bytes(b"%PDF not a resume")
    sid = invite(db, resume_path=str(outside))
    assert c.get(f"/api/v1/screening/session/{sid}").json()["resume_on_file"] is False
    assert start(c, sid).status_code == 400
    assert parsed == []


def test_general_invite_by_email_is_unchanged(env):
    c, db, _ = env
    session = ScreeningSession(id=str(uuid.uuid4()), email="x@x.example", role_title="QA", status="invited")
    db.add(session)
    db.commit()
    page = c.get(f"/api/v1/screening/session/{session.id}").json()
    assert page["status"] == "opened" and page["resume_on_file"] is False
    assert start(c, session.id).status_code == 400
