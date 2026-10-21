"""Ingenium owns hiring: with HIRING_EDITS_IN_FINAI off (the production
setting), the panel's hiring edits answer 410 and change nothing, while the
read views and the AI features keep working. See app/api/hiring_ownership.py.

Runs against a throwaway SQLite file with auth overridden, like the other
recruitment tests.
"""
import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.api import deps, hiring_ownership, recruitment
from app.database import get_db
from app.integrations.ingenium.models import LINK_JOB, IngeniumLink
from app.main import app
from app.models import Application, Candidate, CandidateActivity, Interview, Offer, Role, User, HR_ADMIN

API = "/api/v1/recruitment"


@pytest.fixture()
def SessionFactory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'ownership.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture()
def env(SessionFactory, tmp_path, monkeypatch):
    assert hiring_ownership.HIRING_EDITS_IN_FINAI is False  # the shipped setting
    db = SessionFactory()
    admin = User(id=str(uuid.uuid4()), email="hr@example.com", name="HR", role=HR_ADMIN)
    db.add(admin)
    db.commit()

    def job(title, synced=False):
        role = Role(id=str(uuid.uuid4()), title=title, jd_text="Python", must_have_skills=["Python"],
                    created_by=admin.id, status="open")
        db.add(role)
        db.commit()
        if synced:
            db.add(IngeniumLink(entity_type=LINK_JOB, external_org_id=4, external_id=101, local_id=role.id))
            db.commit()
        return role

    own_job = job("Fin AI Job")
    synced_job = job("Ingenium Job", synced=True)
    cand = Candidate(id=str(uuid.uuid4()), name="Alice", email="alice@example.com", phone="1234567890")
    db.add(cand)
    db.commit()
    application = Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=own_job.id, stage="APPLIED")
    db.add(application)
    offer = Offer(id=str(uuid.uuid4()), application_id=application.id, candidate_id=cand.id,
                  job_id=own_job.id, status="draft")
    db.add(offer)
    db.commit()

    # Resume uploads must never reach Celery or the real pipeline from a test.
    monkeypatch.setattr(recruitment, "RESUME_DIR", str(tmp_path / "resumes"))
    (tmp_path / "resumes").mkdir()
    dispatched = []
    import app.worker as worker
    monkeypatch.setattr(worker, "process_resume_task",
                        SimpleNamespace(delay=lambda upload_id: dispatched.append(upload_id) or SimpleNamespace(id="t")))
    monkeypatch.setattr(recruitment, "_resume_executor", SimpleNamespace(submit=lambda *a, **k: None))
    try:
        from app.rate_limit import limiter
        limiter.reset()
    except Exception:
        pass

    def _db():
        s = SessionFactory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[deps.get_current_user] = lambda: admin
    yield SimpleNamespace(client=TestClient(app), db=db, own_job=own_job, synced_job=synced_job,
                          app=application, offer=offer, dispatched=dispatched)
    app.dependency_overrides.clear()
    db.close()


def _counts(SessionFactory):
    s = SessionFactory()
    try:
        return {m.__name__: s.query(m).count() for m in (Role, Candidate, Application, Interview, Offer, CandidateActivity)}
    finally:
        s.close()


def _retired_calls(env):
    a, j, o = env.app.id, env.own_job.id, env.offer.id
    return [
        ("post", f"{API}/jobs", {"json": {"title": "New Job"}}),
        ("patch", f"{API}/jobs/{j}", {"json": {"location": "Pune"}}),
        ("delete", f"{API}/jobs/{j}", {}),
        ("post", f"{API}/applications/{a}/stage", {"json": {"stage": "SHORTLISTED"}}),
        ("post", f"{API}/applications/{a}/round-outcome", {"json": {"outcome": "next_stage"}}),
        ("post", f"{API}/bulk/stage", {"json": {"application_ids": [a], "stage": "SHORTLISTED"}}),
        ("post", f"{API}/applications/{a}/interviews",
         {"json": {"mode": "human", "scheduled_at": "2030-01-01T10:00:00Z", "add_to_calendar": False}}),
        ("post", f"{API}/applications/{a}/offers", {"json": {"salary": 100}}),
        ("get", f"{API}/applications/{a}/offers", {}),
        ("patch", f"{API}/offers/{o}", {"json": {"status": "accepted"}}),
        ("get", f"{API}/inbox", {}),
        ("post", f"{API}/seed-demo", {}),
        ("post", f"{API}/workflows/runs", {"json": {"template_id": "auto_shortlist", "job_id": j}}),
        ("get", f"{API}/analytics/overview", {}),
        ("get", f"{API}/analytics/trends", {}),
        ("get", f"{API}/analytics/breakdown", {}),
        ("get", f"{API}/analytics/activity", {}),
    ]


def test_every_retired_hiring_edit_answers_410_and_changes_nothing(env, SessionFactory, caplog):
    before = _counts(SessionFactory)
    with caplog.at_level(logging.WARNING, logger="app.api.hiring_ownership"):
        for method, path, kwargs in _retired_calls(env):
            res = getattr(env.client, method)(path, **kwargs)
            assert res.status_code == 410, (method, path, res.status_code, res.text)
            assert "Ingenium" in res.json()["detail"]
    assert _counts(SessionFactory) == before
    s = SessionFactory()
    assert s.get(Application, env.app.id).stage == "APPLIED"
    assert s.get(Offer, env.offer.id).status == "draft"
    s.close()
    # Each refusal is logged with a marker, so remaining callers can be counted.
    assert sum("[ats-retired]" in r.getMessage() for r in caplog.records) == len(_retired_calls(env))


def test_job_views_still_work_and_say_which_jobs_are_ingenium_jobs(env):
    jobs = {j["title"]: j for j in env.client.get(f"{API}/jobs").json()["jobs"]}
    assert jobs["Ingenium Job"]["synced_from_ingenium"] is True
    assert jobs["Fin AI Job"]["synced_from_ingenium"] is False
    one = env.client.get(f"{API}/jobs/{env.synced_job.id}")
    assert one.status_code == 200 and one.json()["synced_from_ingenium"] is True
    assert env.client.get(f"{API}/jobs/{env.own_job.id}/candidates").status_code == 200
    assert env.client.get(f"{API}/applications/{env.app.id}/360").status_code == 200


def test_resume_upload_is_refused_on_an_ingenium_job_but_kept_on_fin_ais_own(env):
    pdf = [("files", ("cv.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n", "application/pdf"))]
    refused = env.client.post(f"{API}/jobs/{env.synced_job.id}/resumes", files=pdf)
    assert refused.status_code == 410
    accepted = env.client.post(f"{API}/jobs/{env.own_job.id}/resumes", files=pdf)
    assert accepted.status_code < 400, accepted.text


def test_ai_interviews_are_still_scheduled(env):
    res = env.client.post(f"{API}/applications/{env.app.id}/interviews", json={
        "mode": "ai_screening", "scheduled_at": "2030-01-01T10:00:00Z",
        "add_to_calendar": False, "send_invite_email": False,
    })
    assert res.status_code != 410, res.text
    assert res.status_code < 400, res.text


def test_only_the_shortlisting_workflow_is_hidden(env):
    ids = [t["id"] for t in env.client.get(f"{API}/workflows/templates").json()["templates"]]
    assert "auto_shortlist" not in ids
    assert {"fraud_check_all", "screening_campaign"} <= set(ids)


def test_the_switch_restores_the_previous_behaviour(env, monkeypatch):
    monkeypatch.setattr(hiring_ownership, "HIRING_EDITS_IN_FINAI", True)
    assert env.client.post(f"{API}/jobs", json={"title": "Restored"}).status_code == 201
    ids = [t["id"] for t in env.client.get(f"{API}/workflows/templates").json()["templates"]]
    assert "auto_shortlist" in ids
