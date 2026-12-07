"""The Ingenium bridge, Fin AI side: off means absent, signed requests only,
jobs/stages mirrored, actions routed through the panel's own handlers, and
results relayed back with retries.

Runs against an in-memory SQLite database and a bare FastAPI app holding only
the bridge router, so it touches neither the dev database nor the network.
"""
import base64
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.config import settings
from app.database import Base, get_db
from app.integrations.ingenium import contract, relay
from app.integrations.ingenium.models import (
    LINK_APPLICATION,
    LINK_JOB,
    LINK_UPLOAD,
    IngeniumInboundEvent,
    IngeniumLink,
    IngeniumOutbox,
    IngeniumSyncState,
)

SECRET = "bridge-test-secret-0123456789abcdefghij"
ORG = 7
PDF = b"%PDF-1.4\n% test\n%%EOF\n"


@pytest.fixture
def db_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    yield factory
    engine.dispose()


@pytest.fixture
def bridge_on(monkeypatch):
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_ENABLED", True)
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_SECRET", SECRET)
    monkeypatch.setattr(settings, "INGENIUM_ORG_IDS", str(ORG))
    monkeypatch.setattr(settings, "INGENIUM_EVENTS_URL", "https://ingenium.test/events")
    monkeypatch.setattr(settings, "INGENIUM_ALLOW_PLAIN_HTTP", False)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://finai.test")


@pytest.fixture
def client(db_factory):
    from app.api import ingenium_integration

    app = FastAPI()
    app.include_router(ingenium_integration.router, prefix="/api/v1")

    def _db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    return TestClient(app)


URL = "/api/v1/integrations/ingenium/events"


def post(client, event, secret=SECRET, direction=contract.TO_FINAI):
    body = json.dumps(event).encode()
    headers = contract.signed_headers(secret, direction, body, event.get("event_id", "x"))
    return client.post(URL, content=body, headers=headers)


def job_event(job_id=11, title="Backend Engineer", status="open", event_id=None):
    return {
        "event_id": event_id or f"job:{job_id}:{uuid.uuid4().hex}",
        "event_type": "job.upserted",
        "organization_id": ORG,
        "data": {"job": {
            "id": job_id, "title": title, "department": "Eng", "location": "Pune",
            "description": "Build APIs", "requirements": ["Python", "SQL"], "status": status,
        }},
    }


def action_event(action, application_id=21, resume=PDF, event_id=None):
    data = {
        "action": action, "application_id": application_id, "finai_application_id": None,
        "requested_by": "hr@acme.example",
        "job": job_event()["data"]["job"],
        "candidate": {"id": 5, "full_name": "Dana Lee", "email": "dana@x.example", "phone": ""},
    }
    if resume is not None:
        data["resume"] = {"filename": "dana.pdf", "content_type": "application/pdf",
                          "data_b64": base64.b64encode(resume).decode()}
    return {"event_id": event_id or f"action:{uuid.uuid4().hex}", "event_type": "action.requested",
            "organization_id": ORG, "data": data}


def make_linked_application(db, stage=models.STAGE_APPLIED, external_id=21):
    role = models.Role(id=str(uuid.uuid4()), title=f"Role {uuid.uuid4().hex[:6]}", status="open")
    cand = models.Candidate(id=str(uuid.uuid4()), email="dana@x.example", name="Dana Lee")
    db.add_all([role, cand])
    db.flush()
    app = models.Application(
        id=str(uuid.uuid4()), candidate_id=cand.id, job_id=role.id, stage=stage,
        ats_score=81, match_score=40,
        score_provenance={"ats_score": {"status": "computed", "source": "llm"},
                          "match_score": {"status": "degraded", "source": "deterministic"}},
        analysis_status="completed",
    )
    db.add(app)
    db.add(IngeniumLink(entity_type=LINK_APPLICATION, external_org_id=ORG, external_id=external_id, local_id=app.id))
    db.commit()
    db.refresh(app)
    db.expunge(app)  # usable after the session closes; tests read ids only
    return app


# ── Off means absent; signatures ─────────────────────────────────────────

def test_everything_404s_when_bridge_is_off(client, monkeypatch):
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_ENABLED", False)
    assert post(client, job_event()).status_code == 404
    assert client.get("/api/v1/integrations/ingenium/status").status_code == 404


def test_enabled_without_secret_or_orgs_is_still_off(client, monkeypatch):
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_ENABLED", True)
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_SECRET", "")
    monkeypatch.setattr(settings, "INGENIUM_ORG_IDS", str(ORG))
    assert post(client, job_event(), secret="").status_code == 404
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_SECRET", SECRET)
    monkeypatch.setattr(settings, "INGENIUM_ORG_IDS", "")
    assert post(client, job_event()).status_code == 404


def test_bad_or_reflected_signatures_are_refused(client, bridge_on):
    assert post(client, job_event(), secret="wrong").status_code == 401
    # A request signed for the other direction cannot be replayed here.
    assert post(client, job_event(), direction=contract.TO_INGENIUM).status_code == 401
    body = json.dumps(job_event()).encode()
    stale = int(time.time()) - contract.MAX_SKEW_SECONDS - 5
    headers = {contract.TIMESTAMP_HEADER: str(stale),
               contract.SIGNATURE_HEADER: contract.sign(SECRET, contract.TO_FINAI, stale, body)}
    assert client.post(URL, content=body, headers=headers).status_code == 401


def test_unlisted_org_is_refused(client, bridge_on):
    event = job_event()
    event["organization_id"] = ORG + 1
    assert post(client, event).status_code == 404


# ── Jobs ─────────────────────────────────────────────────────────────────

def test_job_upsert_creates_updates_and_dedupes(client, bridge_on, db_factory):
    event = job_event(event_id="job:11:1")
    assert post(client, event).json()["status"] == "ok"
    assert post(client, event).json()["status"] == "duplicate"
    db = db_factory()
    link = db.query(IngeniumLink).filter_by(entity_type=LINK_JOB, external_id=11).one()
    role = db.get(models.Role, link.local_id)
    assert role.title == "Backend Engineer" and role.status == "open"
    assert "Requirements:\n- Python\n- SQL" in role.jd_text
    db.close()

    assert post(client, job_event(title="Senior Backend Engineer", status="closed")).status_code == 200
    db = db_factory()
    role = db.get(models.Role, link.local_id)
    assert role.title == "Senior Backend Engineer" and role.status == "closed"
    assert db.query(models.Role).count() == 1
    db.close()


def test_job_title_clash_gets_a_stable_suffix(client, bridge_on, db_factory):
    db = db_factory()
    db.add(models.Role(id="existing", title="Backend Engineer"))
    db.commit()
    db.close()
    assert post(client, job_event(job_id=12)).status_code == 200
    db = db_factory()
    titles = sorted(r.title for r in db.query(models.Role).all())
    assert titles == ["Backend Engineer", "Backend Engineer (Ingenium #12)"]
    assert db.get(models.Role, "existing").jd_text is None  # someone else's role untouched
    db.close()


# ── Actions ──────────────────────────────────────────────────────────────

def test_analyze_queues_the_real_upload_pipeline(client, bridge_on, db_factory, monkeypatch, tmp_path):
    from app.api import recruitment

    dispatched = []
    monkeypatch.setattr(recruitment, "RESUME_DIR", str(tmp_path))
    monkeypatch.setattr(recruitment, "_dispatch", lambda db, upload: dispatched.append(upload.id) or True)

    response = post(client, action_event("analyze"))
    assert response.status_code == 200, response.text
    upload_id = response.json()["upload_id"]
    assert dispatched == [upload_id]

    db = db_factory()
    upload = db.get(models.ResumeUpload, upload_id)
    assert upload.status == "queued"
    with open(upload.stored_path, "rb") as fh:
        assert fh.read() == PDF
    assert db.query(IngeniumLink).filter_by(entity_type=LINK_UPLOAD, external_id=21).one().local_id == upload_id
    batch = db.get(models.ResumeBatch, upload.batch_id)
    service_user = db.get(models.User, batch.uploaded_by)
    assert service_user.email == settings.INGENIUM_SERVICE_USER_EMAIL
    assert service_user.role == models.HR_ADMIN
    db.close()


def test_rejected_action_leaves_no_marker_so_it_can_be_retried(client, bridge_on, db_factory, monkeypatch, tmp_path):
    from app.api import recruitment

    monkeypatch.setattr(recruitment, "RESUME_DIR", str(tmp_path))
    monkeypatch.setattr(recruitment, "_dispatch", lambda db, upload: True)
    event = action_event("analyze", resume=b"not a pdf", event_id="action:retry-me")
    response = post(client, event)
    assert response.status_code == 422 and "PDF" in response.text
    db = db_factory()
    assert db.get(IngeniumInboundEvent, "action:retry-me") is None
    assert db.query(models.ResumeUpload).count() == 0
    db.close()


def test_follow_up_actions_need_a_linked_application(client, bridge_on):
    response = post(client, action_event("fraud_scan", resume=None))
    assert response.status_code == 409


def test_fraud_scan_goes_through_the_panel_handler(client, bridge_on, db_factory, monkeypatch):
    from app.api import recruitment

    db = db_factory()
    app = make_linked_application(db)
    db.close()
    calls = []

    def fake_scan(application_id, db, user):
        calls.append((application_id, user.email))
        return {"id": "scan-1", "status": "scanning"}

    monkeypatch.setattr(recruitment, "trigger_fraud_scan", fake_scan)
    response = post(client, action_event("fraud_scan", resume=None))
    assert response.status_code == 200, response.text
    assert response.json()["fraud_scan_id"] == "scan-1"
    assert calls == [(app.id, settings.INGENIUM_SERVICE_USER_EMAIL)]

    def refuses(application_id, db, user):
        raise HTTPException(status_code=409, detail="This candidate has no resume to scan.")

    monkeypatch.setattr(recruitment, "trigger_fraud_scan", refuses)
    refused = post(client, action_event("fraud_scan", resume=None))
    assert refused.status_code == 409 and "no resume" in refused.text


# ── Stage mirroring ──────────────────────────────────────────────────────

def stage_event(stage, application_id=21):
    return {"event_id": f"stage:{uuid.uuid4().hex}", "event_type": "application.stage_changed",
            "organization_id": ORG,
            "data": {"application_id": application_id, "finai_application_id": "x", "stage": stage}}


def test_stage_is_mirrored_with_an_attributed_timeline_entry(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    db.close()
    assert post(client, stage_event("Interview")).json()["status"] == "mirrored"
    db = db_factory()
    assert db.get(models.Application, app.id).stage == models.STAGE_INTERVIEW
    activity = db.query(models.CandidateActivity).filter_by(application_id=app.id).one()
    assert activity.payload["source"] == "ingenium"
    assert activity.actor_type == "hr"
    db.close()


def test_equivalent_finer_stage_is_left_alone(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db, stage=models.STAGE_SHORTLISTED)
    db.close()
    assert post(client, stage_event("Screening")).json()["status"] == "unchanged"
    db = db_factory()
    assert db.get(models.Application, app.id).stage == models.STAGE_SHORTLISTED
    db.close()


def test_recruitment_stages_mirror_onto_finai_stages_and_show_their_name(client, bridge_on, db_factory):
    """The 2026-10-26 recruitment stages: Fin AI keeps its own stage for every
    count and rule, and shows Ingenium's name while it still applies."""
    from app.services import recruitment_service as rs

    db = db_factory()
    app = make_linked_application(db, stage=models.STAGE_APPLIED)
    db.close()
    steps = [
        ("Initial Screening", "mirrored", models.STAGE_SCREENING),
        ("Recruiter Shortlisted", "mirrored", models.STAGE_SHORTLISTED),
        ("Candidate Contacted", "relabelled", models.STAGE_SHORTLISTED),
        ("Profile Shared with Hiring Manager", "relabelled", models.STAGE_SHORTLISTED),
        ("First Technical Interview", "mirrored", models.STAGE_INTERVIEW),
        ("Documentation & Reference Check", "relabelled", models.STAGE_INTERVIEW),
        ("On Hold", "relabelled", models.STAGE_INTERVIEW),
        ("Offer Released", "mirrored", models.STAGE_OFFER),
        ("Notice Period / Joining Follow-up", "relabelled", models.STAGE_OFFER),
        ("Joined", "mirrored", models.STAGE_HIRED),
        ("Joined", "unchanged", models.STAGE_HIRED),
    ]
    for name, status, finai_stage in steps:
        assert post(client, stage_event(name)).json()["status"] == status, name
        db = db_factory()
        row = db.get(models.Application, app.id)
        assert (row.stage, row.ingenium_stage, rs.stage_label(row)) == (finai_stage, name, name), name
        db.close()
    db = db_factory()
    summaries = [a.summary for a in db.query(models.CandidateActivity).filter_by(application_id=app.id)]
    assert "Stage set to Candidate Contacted in Ingenium" in summaries
    assert "Stage set to Joined in Ingenium" in summaries
    assert len(summaries) == len(steps) - 1  # the repeat adds nothing
    db.close()


def test_stage_events_stamp_the_dashboard_dates_with_ingenium_time(client, bridge_on, db_factory):
    from datetime import datetime, timezone

    db = db_factory()
    app = make_linked_application(db, stage=models.STAGE_APPLIED)
    db.close()

    def at(day):  # Ingenium's version: application updated_at in microseconds
        return int(datetime(2026, 10, day, 9, 30, tzinfo=timezone.utc).timestamp() * 1_000_000)

    for day, name in ((10, "Initial Screening"), (12, "First Technical Interview"), (15, "Offer Released"),
                      (16, "On Hold"), (18, "Offer Accepted"), (25, "Joined")):
        event = stage_event(name)
        event["data"]["version"] = at(day)
        assert post(client, event).status_code == 200, name
    db = db_factory()
    row = db.get(models.Application, app.id)
    got = {k: getattr(row, k).date().isoformat() for k in ("evaluation_at", "offer_at", "hire_at", "joined_at")}
    assert got == {"evaluation_at": "2026-10-10", "offer_at": "2026-10-15", "hire_at": "2026-10-18", "joined_at": "2026-10-25"}
    db.close()


def test_withdrawn_by_candidate_and_unknown_stages(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    db.close()
    assert post(client, stage_event("Withdrawn by Candidate")).json()["status"] == "mirrored"
    assert post(client, stage_event("Lunch")).status_code == 422
    db = db_factory()
    assert db.get(models.Application, app.id).stage == models.STAGE_WITHDRAWN
    db.close()


def test_a_stale_ingenium_name_is_not_shown_after_finai_moves_on(db_factory):
    from app.services import recruitment_service as rs

    db = db_factory()
    app = make_linked_application(db, stage=models.STAGE_SHORTLISTED)
    app.ingenium_stage = "Candidate Contacted"
    assert rs.stage_label(app) == "Candidate Contacted"
    app.stage = models.STAGE_INTERVIEW  # e.g. an AI interview was scheduled in Fin AI
    assert rs.stage_label(app) is None
    db.close()


def test_stage_for_unlinked_application_is_ignored(client, bridge_on):
    assert post(client, stage_event("Interview", application_id=999)).json()["status"] == "ignored"


def test_stage_while_processing_is_retried_not_dropped(client, bridge_on, db_factory):
    db = db_factory()
    make_linked_application(db, stage=models.STAGE_PROCESSING)
    db.close()
    event = stage_event("Interview")
    assert post(client, event).status_code == 503
    db = db_factory()
    assert db.get(IngeniumInboundEvent, event["event_id"]) is None
    db.close()


# ── Relay ────────────────────────────────────────────────────────────────

def test_finished_upload_becomes_a_link_and_a_linked_event(bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db, external_id=99)  # some other linked app, unrelated
    db.query(IngeniumLink).delete()
    upload = models.ResumeUpload(id="up-1", batch_id="b", job_id=app.job_id, original_filename="d.pdf",
                                 status="parsed", application_id=app.id, candidate_id=app.candidate_id)
    db.add(upload)
    db.add(IngeniumLink(entity_type=LINK_UPLOAD, external_org_id=ORG, external_id=21, local_id="up-1"))
    db.commit()

    assert relay.resolve_uploads(db) == 1
    assert relay.resolve_uploads(db) == 0  # idempotent
    link = db.query(IngeniumLink).filter_by(entity_type=LINK_APPLICATION, external_id=21).one()
    assert link.local_id == app.id
    assert db.query(IngeniumLink).filter_by(entity_type=LINK_UPLOAD).count() == 0
    row = db.query(IngeniumOutbox).one()
    data = row.payload["data"]
    assert row.event_type == "application.linked"
    assert data["ingenium_application_id"] == 21 and data["finai_application_id"] == app.id
    assert data["snapshot"]["scores"]["ats_score"]["status"] == "computed"
    assert data["snapshot"]["scores"]["match_score"]["status"] == "degraded"
    assert data["finai_url"] == f"http://finai.test/recruitment/jobs/{app.job_id}/candidates/{app.id}"
    db.close()


def test_failed_upload_is_reported(bridge_on, db_factory):
    db = db_factory()
    db.add(models.ResumeUpload(id="up-2", batch_id="b", job_id="j", original_filename="d.pdf",
                               status="failed", error="No readable text", attempts=1))
    db.add(IngeniumLink(entity_type=LINK_UPLOAD, external_org_id=ORG, external_id=21, local_id="up-2"))
    db.commit()
    assert relay.resolve_uploads(db) == 1
    row = db.query(IngeniumOutbox).one()
    assert row.event_type == "analysis.failed" and "No readable text" in row.payload["data"]["error"]
    db.close()


def test_activity_is_forwarded_once_and_mirrors_are_not_echoed(bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.add(IngeniumSyncState(key=relay.CURSOR_ACTIVITY, cursor_ts=past - timedelta(minutes=1), cursor_id=""))
    db.add_all([
        models.CandidateActivity(id="a1", candidate_id=app.candidate_id, application_id=app.id,
                                 event_type="candidate.fraud_scanned", actor_type="ai",
                                 summary="Fraud scan completed — status: complete", payload={}, created_at=past),
        models.CandidateActivity(id="a2", candidate_id=app.candidate_id, application_id=app.id,
                                 event_type="candidate.interview_stage", actor_type="hr",
                                 summary="Stage set in Ingenium", payload={"source": "ingenium"},
                                 created_at=past + timedelta(seconds=1)),
        models.CandidateActivity(id="a3", candidate_id=app.candidate_id, application_id=None,
                                 event_type="candidate.created", actor_type="system",
                                 summary="unlinked", payload={}, created_at=past),
    ])
    db.commit()
    assert relay.forward_activity(db) == 1
    assert relay.forward_activity(db) == 0
    row = db.query(IngeniumOutbox).one()
    assert row.event_id == "finai:activity:a1"
    assert row.payload["data"]["activity"]["summary"].startswith("Fraud scan completed")
    db.close()


class FakeHttp:
    def __init__(self, status=200, text='{"status": "ok"}'):
        self.status, self.text, self.requests = status, text, []

    def post(self, url, data, headers, timeout, allow_redirects=True):
        assert allow_redirects is False, "signed bodies must never follow a redirect"
        self.requests.append((url, data, headers))
        return type("R", (), {"status_code": self.status, "text": self.text})()


def test_delivery_signs_retries_and_gives_up(bridge_on, db_factory):
    db = db_factory()
    relay.enqueue(db, ORG, "finai:e1", "candidate.fraud_scanned", {"ingenium_application_id": 21})
    db.commit()
    db.close()

    down = FakeHttp(503, "maintenance")
    assert relay.dispatch_once(db_factory, down) == 0
    db = db_factory()
    row = db.query(IngeniumOutbox).one()
    assert row.status == "pending" and row.attempts == 1 and "503" in row.last_error
    db.close()
    assert relay.dispatch_once(db_factory, down) == 0  # backoff: not due yet
    assert len(down.requests) == 1

    db = db_factory()
    row = db.query(IngeniumOutbox).one()
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    db.close()
    up = FakeHttp(200)
    assert relay.dispatch_once(db_factory, up) == 1
    url, body, headers = up.requests[0]
    assert url == "https://ingenium.test/events"
    assert contract.verify(SECRET, contract.TO_INGENIUM, headers[contract.TIMESTAMP_HEADER],
                           headers[contract.SIGNATURE_HEADER], body)
    assert json.loads(body)["organization_id"] == ORG

    db = db_factory()
    relay.enqueue(db, ORG, "finai:e2", "candidate.fraud_scanned", {"ingenium_application_id": 404})
    db.commit()
    db.close()
    relay.dispatch_once(db_factory, FakeHttp(404, "Unknown application"))
    db = db_factory()
    assert db.query(IngeniumOutbox).filter_by(event_id="finai:e2").one().status == "dead"
    db.close()


def test_relay_does_not_start_unless_fully_configured(monkeypatch, db_factory):
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_ENABLED", True)
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_SECRET", "")
    assert relay.start_relay(db_factory) is None


def test_contract_matches_ingenium_copy():
    """The two copies are kept in sync by hand; the stage maps are what
    would silently corrupt data if they drifted, so pin them here."""
    assert contract.CONTRACT_VERSION == "1"
    legacy = {"Applied", "Screening", "Interview", "Offer", "Hired", "Rejected", "Withdrawn"}
    for stage, finai_stage in contract.INGENIUM_TO_FINAI_STAGE.items():
        assert finai_stage in models.ALL_STAGES, stage
        if stage in legacy:  # the earlier names still round-trip exactly
            assert contract.FINAI_TO_INGENIUM_STAGE[finai_stage] == stage
    assert set(contract.FINAI_TO_INGENIUM_STAGE) == set(models.ALL_STAGES) | {models.STAGE_PROCESSING}
    # The recruitment stages, all of them, as Ingenium sends them.
    recruitment = [
        "Resume Received", "Initial Screening", "Recruiter Shortlisted", "Candidate Contacted",
        "Profile Shared with Hiring Manager", "Hiring Manager Shortlisted", "First Technical Interview",
        "Practical Assessment", "Managerial / Final Interview", "HR Discussion",
        "Documentation & Reference Check", "Offer Released", "Offer Accepted",
        "Notice Period / Joining Follow-up", "Joined", "Rejected", "Withdrawn by Candidate",
    ]
    assert all(name in contract.INGENIUM_TO_FINAI_STAGE for name in recruitment)
    assert contract.INGENIUM_ON_HOLD == "On Hold" and "On Hold" not in contract.INGENIUM_TO_FINAI_STAGE


# ── Review fixes ─────────────────────────────────────────────────────────

def test_short_secret_keeps_the_bridge_off(client, bridge_on, monkeypatch):
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_SECRET", "x" * 31)
    assert post(client, job_event(), secret="x" * 31).status_code == 404


def test_stale_stage_is_not_applied(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    db.close()
    newer = stage_event("Interview")
    newer["data"]["version"] = 200
    older = stage_event("Rejected")
    older["data"]["version"] = 100
    assert post(client, newer).json()["status"] == "mirrored"
    assert post(client, older).json()["status"] == "stale"
    db = db_factory()
    assert db.get(models.Application, app.id).stage == models.STAGE_INTERVIEW
    db.close()


def test_stale_job_update_is_not_applied(client, bridge_on, db_factory):
    newer = job_event(title="Staff Engineer")
    newer["data"]["version"] = 200
    older = job_event(title="Junior Engineer")
    older["data"]["version"] = 100
    assert post(client, newer).status_code == 200
    assert post(client, older).status_code == 200
    db = db_factory()
    assert [r.title for r in db.query(models.Role).all()] == ["Staff Engineer"]
    db.close()


def test_analyze_does_not_overwrite_a_newer_job_or_double_queue(client, bridge_on, db_factory, monkeypatch, tmp_path):
    from app.api import recruitment

    monkeypatch.setattr(recruitment, "RESUME_DIR", str(tmp_path))
    monkeypatch.setattr(recruitment, "_dispatch", lambda db, upload: True)
    newer = job_event(title="Staff Engineer")
    newer["data"]["version"] = 200
    assert post(client, newer).status_code == 200
    # The action carries the job as it was when clicked ("Backend Engineer").
    assert post(client, action_event("analyze")).status_code == 200
    db = db_factory()
    assert [r.title for r in db.query(models.Role).all()] == ["Staff Engineer"]
    db.close()
    # Still queued: a second analyze is refused instead of re-running the LLM.
    again = post(client, action_event("analyze"))
    assert again.status_code == 409 and "already analysing" in again.text


def test_delivery_requires_an_ack_and_a_safe_url(bridge_on, db_factory, monkeypatch):
    db = db_factory()
    relay.enqueue(db, ORG, "finai:ack", "candidate.fraud_scanned", {"ingenium_application_id": 21})
    db.commit()
    db.close()

    # 200 with another app's HTML page (a misrouted URL) is not a delivery.
    assert relay.dispatch_once(db_factory, FakeHttp(200, "<!doctype html><html></html>")) == 0
    db = db_factory()
    row = db.query(IngeniumOutbox).one()
    assert row.status == "pending" and "acknowledgement" in row.last_error
    row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    db.close()

    # Plain http to a non-loopback host is refused without sending or burning an attempt.
    monkeypatch.setattr(settings, "INGENIUM_EVENTS_URL", "http://200.141.8.130/ingenium/api/v1/x")
    http = FakeHttp()
    assert relay.dispatch_once(db_factory, http) == 0 and http.requests == []
    db = db_factory()
    assert db.query(IngeniumOutbox).one().attempts == 1
    db.close()

    # ...unless explicitly allowed (the host-local IP case in the runbook).
    monkeypatch.setattr(settings, "INGENIUM_ALLOW_PLAIN_HTTP", True)
    assert relay.dispatch_once(db_factory, http) == 1


def test_concurrent_duplicate_action_is_a_duplicate_not_a_500(bridge_on, db_factory, monkeypatch):
    from app.integrations.ingenium import service

    db = db_factory()
    db.add(IngeniumInboundEvent(event_id="action:race", event_type="action.requested"))
    db.commit()
    db.close()
    # Simulate the race: the pre-check misses the row another worker just wrote.
    monkeypatch.setattr(service, "already_applied", lambda db, event_id: False)
    db = db_factory()
    result = service.apply_event(db, action_event("fraud_scan", resume=None, event_id="action:race"))
    assert result == {"status": "duplicate"}
    db.close()



# ── Interviews scheduled in Ingenium ─────────────────────────────────────

def interview_event(version, *, status="scheduled", when="2026-11-02T10:00:00+00:00",
                    interviewer="ada@acme.example", application_id=21, interview_id=501):
    return {
        "event_id": f"interview:{interview_id}:{version}", "event_type": "interview.upserted",
        "organization_id": ORG,
        "data": {
            "application_id": application_id, "finai_application_id": "x", "version": version,
            "interview": {"id": interview_id, "application_id": application_id, "scheduled_at": when,
                          "interview_type": "Technical", "interviewer": interviewer, "mode": "Video",
                          "stage": None, "status": status},
        },
    }


def test_interview_is_created_moved_and_cancelled(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    db.close()

    assert post(client, interview_event(100)).json()["status"] == "created"
    assert post(client, interview_event(200, when="2026-11-03T15:30:00+00:00")).json()["status"] == "updated"
    assert post(client, interview_event(300, status="cancelled", when="2026-11-03T15:30:00+00:00")).json()["status"] == "updated"

    db = db_factory()
    rows = db.query(models.Interview).filter_by(application_id=app.id).all()
    assert len(rows) == 1
    iv = rows[0]
    assert iv.status == "cancelled" and iv.mode == "human"
    assert iv.scheduled_at.replace(tzinfo=None) == datetime(2026, 11, 3, 15, 30)
    assert iv.interviewer_email == "ada@acme.example"   # scopes Fin AI's interviewer role
    assert "Technical" in iv.status_detail
    events = [a.event_type for a in db.query(models.CandidateActivity)
              .filter_by(application_id=app.id).order_by(models.CandidateActivity.created_at).all()]
    assert events == ["candidate.interview_scheduled", "candidate.interview_rescheduled",
                      "candidate.interview_cancelled"]
    assert all(a.payload["source"] == "ingenium"
               for a in db.query(models.CandidateActivity).filter_by(application_id=app.id))
    db.close()


def test_stale_interview_update_is_skipped(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    db.close()
    assert post(client, interview_event(200, when="2026-11-03T15:30:00+00:00")).json()["status"] == "created"
    # An older reschedule retried late must not move the interview back.
    assert post(client, interview_event(100, when="2026-11-02T10:00:00+00:00")).json()["status"] == "stale"
    db = db_factory()
    iv = db.query(models.Interview).filter_by(application_id=app.id).one()
    assert iv.scheduled_at.replace(tzinfo=None) == datetime(2026, 11, 3, 15, 30)
    db.close()


def test_interviewer_name_is_not_used_as_an_access_scope(client, bridge_on, db_factory):
    db = db_factory()
    app = make_linked_application(db)
    db.close()
    post(client, interview_event(100, interviewer="Ada Lovelace"))
    db = db_factory()
    iv = db.query(models.Interview).filter_by(application_id=app.id).one()
    assert iv.interviewer_email is None and "Ada Lovelace" in iv.status_detail
    db.close()


def test_interview_for_unanalysed_application_is_ignored(client, bridge_on, db_factory):
    assert post(client, interview_event(100, application_id=999)).json()["status"] == "ignored"
    db = db_factory()
    assert db.query(models.Interview).count() == 0
    db.close()


def test_interview_mirror_is_not_echoed_back_to_ingenium(client, bridge_on, db_factory):
    db = db_factory()
    make_linked_application(db)
    db.add(IngeniumSyncState(key=relay.CURSOR_ACTIVITY,
                             cursor_ts=datetime.now(timezone.utc) - timedelta(hours=1), cursor_id=""))
    db.commit()
    db.close()
    post(client, interview_event(100))
    db = db_factory()
    # Backdate past the settle window so the relay would pick it up if it were going to.
    for a in db.query(models.CandidateActivity).all():
        a.created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db.commit()
    assert relay.forward_activity(db) == 0
    assert db.query(IngeniumOutbox).count() == 0
    db.close()


def test_resend_with_same_time_does_not_log_a_false_reschedule(client, bridge_on, db_factory):
    """Regression: SQLite hands back naive datetimes, so comparing the stored
    time with the incoming aware one always differed, and an update that only
    changed the interviewer logged "Interview moved" on the timeline."""
    db = db_factory()
    app = make_linked_application(db)
    db.close()
    assert post(client, interview_event(100)).json()["status"] == "created"
    resent = post(client, interview_event(200, interviewer="bob@acme.example")).json()
    assert resent["status"] == "updated"
    db = db_factory()
    iv = db.query(models.Interview).filter_by(application_id=app.id).one()
    assert iv.interviewer_email == "bob@acme.example"
    events = [a.event_type for a in db.query(models.CandidateActivity).filter_by(application_id=app.id)]
    assert events == ["candidate.interview_scheduled"]  # no false "moved" entry
    db.close()


# ── Synced roles show under Positions ─────────────────────────────────────

def _positions_for(db, role_name):
    """What Fin AI's HR Positions list returns for a user of that role."""
    from app.api import recruitment

    user = models.User(id=str(uuid.uuid4()), email=f"{role_name}-{uuid.uuid4().hex[:6]}@finai.test", name=role_name, role=role_name)
    db.add(user)
    db.commit()
    return [j["title"] for j in recruitment.list_jobs(db=db, user=user)["jobs"]]


def test_synced_job_is_listed_under_positions(client, bridge_on, db_factory):
    # Positions hides unowned (agent-created) roles; synced roles used to be
    # created unowned, so they were in the database but nobody could see them.
    assert post(client, job_event(job_id=24, title="Dussehra")).status_code == 200
    db = db_factory()
    role = db.query(models.Role).filter_by(title="Dussehra").one()
    owner = db.get(models.User, role.created_by)
    assert owner.email == settings.INGENIUM_SERVICE_USER_EMAIL and owner.role == models.HR_ADMIN
    assert "Dussehra" in _positions_for(db, models.HR_ADMIN)
    assert "Dussehra" in _positions_for(db, models.RECRUITER)
    db.close()


def test_roles_synced_before_the_fix_are_claimed_but_agent_roles_are_not(bridge_on, db_factory, monkeypatch):
    from app.integrations.ingenium import service

    db = db_factory()
    synced = models.Role(id=str(uuid.uuid4()), title="Old synced role", status="open")
    agent = models.Role(id=str(uuid.uuid4()), title="Agent-made role", status="open")
    db.add_all([synced, agent])
    db.flush()
    service.set_link(db, LINK_JOB, ORG, 99, synced.id)
    db.commit()
    synced_id, agent_id = synced.id, agent.id
    assert "Old synced role" not in _positions_for(db, models.HR_ADMIN)

    monkeypatch.setattr(relay.Relay, "start", lambda self: None)  # no background thread
    assert relay.start_relay(db_factory) is not None
    db.close()

    db = db_factory()
    assert db.get(models.Role, synced_id).created_by is not None
    assert db.get(models.Role, agent_id).created_by is None  # agent rows stay agent rows
    assert "Old synced role" in _positions_for(db, models.HR_ADMIN)
    assert service.claim_linked_roles(db) == 0  # idempotent
    db.close()


def test_existing_unowned_synced_role_is_claimed_on_its_next_update(client, bridge_on, db_factory):
    assert post(client, job_event(job_id=31, title="Legacy")).status_code == 200
    db = db_factory()
    role = db.query(models.Role).filter_by(title="Legacy").one()
    role.created_by = None  # as synced before the fix
    db.commit()
    db.close()
    assert post(client, job_event(job_id=31, title="Legacy", event_id="again")).status_code == 200
    db = db_factory()
    assert db.query(models.Role).filter_by(title="Legacy").one().created_by is not None
    db.close()


# ── Every candidate is mirrored (application.upserted) ────────────────────

def upsert_event(application_id=41, name="Ravan Kumar", email="ravan@x.example", phone="+91 98765 43210",
                 stage="Applied", job_id=11, event_id=None):
    return {
        "event_id": event_id or f"application:{application_id}:{uuid.uuid4().hex}",
        "event_type": "application.upserted",
        "organization_id": ORG,
        "data": {
            "application_id": application_id, "stage": stage, "version": 1,
            "job": job_event(job_id=job_id)["data"]["job"],
            "candidate": {"id": 9, "name": name, "email": email, "phone": phone,
                          "location": "Pune", "designation": "QA Lead"},
        },
    }


def test_candidate_without_resume_is_mirrored_unanalysed_and_linked_back(client, bridge_on, db_factory):
    response = post(client, upsert_event())
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "mirrored"
    db = db_factory()
    link = db.query(IngeniumLink).filter_by(entity_type=LINK_APPLICATION, external_id=41).one()
    app = db.get(models.Application, link.local_id)
    cand = db.get(models.Candidate, app.candidate_id)
    assert (cand.name, cand.email, cand.phone, cand.source) == ("Ravan Kumar", "ravan@x.example", "+91 98765 43210", "ingenium")
    from app.field_crypto import lookup_key  # digits when encryption is off, a blind index when on
    assert cand.email_key == "ravan@x.example" and cand.phone_key == lookup_key("phone", "9876543210")
    assert app.stage == models.STAGE_APPLIED and app.analysis_status == "not_requested"
    assert app.ats_score is None and app.match_score is None  # no AI was run
    role = db.get(models.Role, app.job_id)
    assert role.title == "Backend Engineer" and role.created_by is not None
    # The mirror's own activity is never echoed back to Ingenium...
    acts = db.query(models.CandidateActivity).filter_by(application_id=app.id).all()
    assert [a.payload.get("source") for a in acts] == ["ingenium"]
    # ...but Ingenium is told the two records are linked.
    out = db.query(IngeniumOutbox).filter_by(event_type="application.linked").one()
    assert out.payload["data"]["ingenium_application_id"] == 41
    assert out.payload["data"]["finai_application_id"] == app.id
    assert out.payload["data"]["snapshot"]["analysis_status"] == "not_requested"
    db.close()


def test_mirrored_candidate_shows_on_the_job_page(client, bridge_on, db_factory):
    from app.api import recruitment

    post(client, upsert_event())
    db = db_factory()
    role = db.query(models.Role).filter_by(title="Backend Engineer").one()
    hr = models.User(id=str(uuid.uuid4()), email=f"hr-{uuid.uuid4().hex[:6]}@finai.test", name="hr", role=models.HR_ADMIN)
    db.add(hr)
    db.commit()
    rows, total = recruitment.rs.list_applications(db, hr, role.id, page=1, page_size=25)
    rows = [recruitment._application_out(app, cand, hr) for app, cand in rows]
    assert [r["candidate"]["name"] for r in rows] == ["Ravan Kumar"]
    db.close()


def test_re_sent_upsert_refreshes_identity_and_stays_idempotent(client, bridge_on, db_factory):
    post(client, upsert_event())
    assert post(client, upsert_event(name="Ravan K. Sharma", stage="Interview")).json()["status"] == "updated"
    db = db_factory()
    assert db.query(models.Application).count() == 1 and db.query(models.Candidate).count() == 1
    cand = db.query(models.Candidate).one()
    assert cand.name == "Ravan K. Sharma"
    # Stage stays Ingenium's stage feed's job, not this event's.
    assert db.query(models.Application).one().stage == models.STAGE_APPLIED
    assert db.query(IngeniumOutbox).filter_by(event_type="application.linked").count() == 1
    db.close()


def test_a_person_fin_ai_already_knew_is_reused_and_not_overwritten(client, bridge_on, db_factory):
    db = db_factory()
    known = models.Candidate(id=str(uuid.uuid4()), name="Ravan Kumar", email="ravan@x.example",
                             email_key="ravan@x.example", location="Mumbai", source="bulk_upload")
    db.add(known)
    db.commit()
    known_id = known.id
    db.close()
    post(client, upsert_event(name="R. Kumar"))
    db = db_factory()
    assert db.query(models.Candidate).count() == 1
    cand = db.get(models.Candidate, known_id)
    assert (cand.name, cand.location, cand.current_role) == ("Ravan Kumar", "Mumbai", "QA Lead")  # blanks filled only
    db.close()


def test_round_stages_mirror_as_interview(client, bridge_on, db_factory):
    post(client, upsert_event(stage="Practical 1"))
    db = db_factory()
    assert db.query(models.Application).one().stage == models.STAGE_INTERVIEW
    db.close()


def test_analysis_is_allowed_on_a_mirrored_application_and_pinned_to_it(client, bridge_on, db_factory, monkeypatch, tmp_path):
    from app.api import recruitment

    monkeypatch.setattr(recruitment, "RESUME_DIR", str(tmp_path))
    monkeypatch.setattr(recruitment, "_dispatch", lambda db, upload: True)
    post(client, upsert_event(application_id=21))
    response = post(client, action_event("analyze", application_id=21))
    assert response.status_code == 200, response.text
    db = db_factory()
    app = db.get(models.Application, db.query(IngeniumLink).filter_by(entity_type=LINK_APPLICATION, external_id=21).one().local_id)
    upload = db.get(models.ResumeUpload, response.json()["upload_id"])
    assert upload.candidate_id == app.candidate_id and upload.job_id == app.job_id
    db.close()


def test_analysis_is_still_refused_once_analysed(client, bridge_on, db_factory):
    db = db_factory()
    make_linked_application(db)  # analysis_status="completed"
    db.close()
    response = post(client, action_event("analyze", application_id=21))
    assert response.status_code == 409


# ── Round outcome (Fin AI decides a round; Ingenium's board follows) ──────

def _hr(db):
    user = models.User(id=str(uuid.uuid4()), email=f"hr-{uuid.uuid4().hex[:6]}@finai.test", name="Hema HR",
                       role=models.HR_ADMIN)
    db.add(user)
    db.commit()
    return user


@pytest.mark.parametrize("start, outcome, final", [
    (models.STAGE_APPLIED, "next_stage", models.STAGE_INTERVIEW),
    (models.STAGE_INTERVIEW, "next_stage", models.STAGE_INTERVIEW),
    (models.STAGE_INTERVIEW, "offer", models.STAGE_OFFER),
    (models.STAGE_SHORTLISTED, "not_shortlisted", models.STAGE_REJECTED),
])
def test_round_outcome_moves_fin_ai_and_is_forwarded_with_the_outcome(bridge_on, db_factory, start, outcome, final):
    from app.integrations.ingenium import service

    db = db_factory()
    app = make_linked_application(db, stage=start)
    app = db.get(models.Application, app.id)
    db.add(IngeniumSyncState(key=relay.CURSOR_ACTIVITY,
                             cursor_ts=datetime.now(timezone.utc) - timedelta(hours=1), cursor_id=""))
    db.commit()
    result = service.record_round_outcome(db, app, _hr(db), outcome, "strong panel")
    db.commit()
    assert result["stage"] == final and db.get(models.Application, app.id).stage == final
    act = db.query(models.CandidateActivity).filter_by(application_id=app.id, event_type="candidate.round_outcome").one()
    assert act.payload["outcome"] == outcome and "Hema HR" in act.summary
    monkeypatch_settle = relay.SETTLE_SECONDS
    relay.SETTLE_SECONDS = 0
    try:
        relay.forward_activity(db)
    finally:
        relay.SETTLE_SECONDS = monkeypatch_settle
    sent = [o.payload for o in db.query(IngeniumOutbox).all() if o.event_type == "candidate.round_outcome"]
    assert sent and sent[0]["data"]["activity"]["outcome"] == outcome
    assert sent[0]["data"]["ingenium_application_id"] == 21
    db.close()


def test_round_outcome_needs_an_ingenium_candidate_and_an_open_pipeline(bridge_on, db_factory):
    from app.integrations.ingenium import service

    db = db_factory()
    linked = db.get(models.Application, make_linked_application(db, stage=models.STAGE_REJECTED).id)
    with pytest.raises(service.Rejected) as finished:
        service.record_round_outcome(db, linked, _hr(db), "offer")
    assert finished.value.status_code == 409
    role = models.Role(id=str(uuid.uuid4()), title="Local", status="open")
    cand = models.Candidate(id=str(uuid.uuid4()), name="Only Fin AI")
    db.add_all([role, cand])
    db.flush()
    local = models.Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=role.id, stage=models.STAGE_APPLIED)
    db.add(local)
    db.commit()
    with pytest.raises(service.Rejected) as unlinked:
        service.record_round_outcome(db, local, _hr(db), "next_stage")
    assert unlinked.value.status_code == 409
    with pytest.raises(service.Rejected):
        service.record_round_outcome(db, linked, _hr(db), "maybe")
    db.close()


def test_upcoming_interviews_query_is_signed_scoped_and_future_only(client, bridge_on, db_factory):
    from app.integrations.ingenium import service

    db = db_factory()
    app = db.get(models.Application, make_linked_application(db).id)
    soon = datetime.now(timezone.utc) + timedelta(days=2)
    past = datetime.now(timezone.utc) - timedelta(days=2)
    ivs = [
        models.Interview(id="iv-ai", application_id=app.id, candidate_id=app.candidate_id, job_id=app.job_id,
                         mode="ai_screening", scheduled_at=soon, status="scheduled"),
        models.Interview(id="iv-past", application_id=app.id, candidate_id=app.candidate_id, job_id=app.job_id,
                         mode="telephonic", scheduled_at=past, status="scheduled"),
        models.Interview(id="iv-cancel", application_id=app.id, candidate_id=app.candidate_id, job_id=app.job_id,
                         mode="human", scheduled_at=soon, status="cancelled"),
        models.Interview(id="iv-mirror", application_id=app.id, candidate_id=app.candidate_id, job_id=app.job_id,
                         mode="human", scheduled_at=soon, status="scheduled"),
    ]
    db.add_all(ivs)
    service.set_link(db, "interview", ORG, 501, "iv-mirror")  # came from Ingenium
    db.commit()
    db.close()

    def ask(org, secret=SECRET):
        body = json.dumps({"query": "upcoming_interviews", "organization_id": org}).encode()
        headers = contract.signed_headers(secret, contract.TO_FINAI, body, "q")
        return client.post("/api/v1/integrations/ingenium/query", content=body, headers=headers)

    ok = ask(ORG)
    assert ok.status_code == 200, ok.text
    assert ok.json()["total"] == 1
    assert [i["id"] for i in ok.json()["interviews"]] == ["iv-ai"]
    assert ok.json()["interviews"][0]["candidate_name"] == "Dana Lee"
    assert ask(ORG, secret="wrong-secret-" + "x" * 40).status_code == 401
    assert ask(ORG + 1).status_code == 404


def test_candidate_page_says_whether_it_is_synced(bridge_on, db_factory):
    from app.api import recruitment

    db = db_factory()
    app = make_linked_application(db)
    assert recruitment._ingenium_link_info(db, app.id) == {"linked": True, "application_id": 21}
    assert recruitment._ingenium_link_info(db, "nope") == {"linked": False, "application_id": None}
    db.close()


# ── Questions for HR from a job description (Ingenium job request form) ───

def _ask_jd(client, jd, org=ORG):
    body = json.dumps({"query": "jd_questions", "organization_id": org, "jd": jd}).encode()
    headers = contract.signed_headers(SECRET, contract.TO_FINAI, body, "q-jd")
    return client.post("/api/v1/integrations/ingenium/query", content=body, headers=headers)


def test_jd_questions_come_from_the_model(client, bridge_on, monkeypatch):
    from app.services import llm_service

    seen = {}

    def fake(prompt, system_instruction=None, **kw):
        seen["prompt"], seen["system"] = prompt, system_instruction
        return {"questions": ["What CTC range is approved?", "Is Kafka a must-have?",
                              "Can the team accept a 60-day notice?", "Is Kafka a must-have?"]}

    monkeypatch.setattr(llm_service, "generate_json", fake)
    r = _ask_jd(client, {"job_title": "Data Engineer", "required_skills": "Kafka, Spark",
                         "location": "Vadodara", "total_experience_years": 5})
    assert r.status_code == 200, r.text
    assert r.json() == {"source": "ai", "questions": [
        "What CTC range is approved?", "Is Kafka a must-have?", "Can the team accept a 60-day notice?"]}
    assert "Data Engineer" in seen["prompt"] and "Vadodara" in seen["prompt"]
    assert "Total experience (years): 5" in seen["prompt"]


def test_jd_questions_fall_back_when_the_model_fails(client, bridge_on, monkeypatch):
    from app.services import llm_service

    def broken(*a, **k):
        raise RuntimeError("all keys exhausted")

    monkeypatch.setattr(llm_service, "generate_json", broken)
    r = _ask_jd(client, {"job_title": "QA Lead"})
    assert r.status_code == 200
    body = r.json()
    assert body["source"] == "fallback" and 5 <= len(body["questions"]) <= 8
    assert any("QA Lead" in q for q in body["questions"])


def test_jd_questions_need_an_enabled_organization(client, bridge_on):
    assert _ask_jd(client, {"job_title": "X"}, org=ORG + 1).status_code == 404


# ── Re-match once a job gets its description ─────────────────────────────

NO_JD = "This job has no description to match against."


def _unmatched_application(db, external_job_id=11, scored=False):
    """An Ingenium job synced with only a title, and a resume Fin AI analysed
    for it: parsed, but never matched because there was no JD."""
    role = models.Role(id=str(uuid.uuid4()), title=f"Sr. QA {external_job_id}", status="open")
    cand = models.Candidate(id=str(uuid.uuid4()), name="Dana Lee", skills=["Selenium", "Python"],
                            experience_text="4 Years", summary="QA engineer", resume_text="Dana Lee, QA ...")
    db.add_all([role, cand])
    db.flush()
    prov = {"ats_score": {"status": "computed", "source": "llm"},
            "match_score": {"status": "not_computed", "source": None, "reason": NO_JD}}
    if scored:
        prov["match_score"] = {"status": "computed", "source": "llm"}
    app = models.Application(
        id=str(uuid.uuid4()), candidate_id=cand.id, job_id=role.id, stage=models.STAGE_APPLIED,
        ats_score=70, match_score=55 if scored else None, score_provenance=prov,
        analysis_status="completed" if scored else "partial",
    )
    db.add(app)
    db.add(IngeniumLink(entity_type=LINK_JOB, external_org_id=ORG, external_id=external_job_id, local_id=role.id))
    db.commit()
    return role.id, app.id


def _queued(monkeypatch):
    from app import worker

    sent = []
    monkeypatch.setattr(worker.rematch_application_task, "delay", lambda app_id: sent.append(app_id))
    return sent


def test_job_getting_a_description_rematches_unscored_applications(client, bridge_on, db_factory, monkeypatch):
    db = db_factory()
    _, app_id = _unmatched_application(db)
    _, scored_id = _unmatched_application(db, external_job_id=12, scored=True)
    db.close()
    sent = _queued(monkeypatch)

    assert post(client, job_event(job_id=11, title="Sr. QA 11")).json()["rematched"] == 1
    assert sent == [app_id]
    # The same description again changes nothing, so nothing is re-queued.
    assert post(client, job_event(job_id=11, title="Sr. QA 11")).json()["rematched"] == 0
    # An application that already has a score is never re-scored by a JD edit.
    post(client, job_event(job_id=12, title="Sr. QA 12"))
    assert scored_id not in sent


def test_job_still_without_description_queues_nothing(client, bridge_on, db_factory, monkeypatch):
    db = db_factory()
    _unmatched_application(db)
    db.close()
    sent = _queued(monkeypatch)
    event = job_event(job_id=11, title="Sr. QA 11")
    event["data"]["job"].update(description="", requirements=[])
    assert post(client, event).json()["rematched"] == 0
    assert sent == []


def test_rematch_fills_the_three_tiles_and_tells_ingenium(db_factory, monkeypatch):
    from app.services import hiring_service
    from app.services import recruitment_service as rs

    db = db_factory()
    role_id, app_id = _unmatched_application(db)
    role = db.get(models.Role, role_id)
    role.jd_text = "Senior QA. Requirements:\n- Selenium\n- Java"
    db.commit()
    seen = {}

    def fake_match(profile, requirement, title, trace_id=None):
        seen.update(profile=profile, requirement=requirement)
        return {"match_score": 78, "recommendation": "Shortlist",
                "matched_skills": ["Selenium"], "missing_skills": ["Java"]}

    monkeypatch.setattr(hiring_service, "match_candidate_to_requirement", fake_match)
    assert rs.rematch_application(db, app_id)["outcome"] == "matched"

    app = db.get(models.Application, app_id)
    assert (app.match_score, app.recommendation) == (78, "Shortlist")
    assert (app.matched_skills, app.missing_skills, app.skill_match_score) == (["Selenium"], ["Java"], 50)
    assert rs.score_view(app, "match_score")["value"] == 78
    assert app.score_provenance["ats_score"]["status"] == "computed"  # left as it was
    assert app.analysis_status == "completed"
    assert seen["profile"]["skills"] == ["Selenium", "Python"] and "Selenium" in seen["requirement"]
    activity = db.query(models.CandidateActivity).filter_by(
        application_id=app_id, event_type="candidate.analysis_completed").one()
    assert "78%" in activity.summary  # forwarded to Ingenium by the relay like any activity
    # Idempotent: a duplicate task finds it already matched and does nothing.
    assert rs.rematch_application(db, app_id)["outcome"] == "skipped"
    db.close()
