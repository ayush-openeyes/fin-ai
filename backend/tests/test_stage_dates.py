"""Dashboard stage-date columns: first date each milestone was reached
(Evaluation, Offer, Hire = offer accepted, Joined), shown per candidate with
the position's opened date and the date the candidate was added."""
import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.api import deps
from app.database import get_db
from app.main import app
from app.models import HR_ADMIN, Application, Candidate, Role, User
from app.services import recruitment_service as rs

D = lambda day: datetime(2026, 10, day, 9, 0, tzinfo=timezone.utc)  # noqa: E731


def test_milestones_for_each_stage():
    m = rs.milestones_for
    assert m(ingenium_stage="Candidate Contacted") == ("evaluation_at",)
    assert m(ingenium_stage="Technical") == ("evaluation_at",)  # older history
    assert m(ingenium_stage="Offer Released") == ("offer_at",)
    assert m(ingenium_stage="Notice Period / Joining Follow-up") == ("hire_at",)
    assert m(ingenium_stage="Joined") == ("hire_at", "joined_at")
    assert m(ingenium_stage="Hired") == ("hire_at", "joined_at")
    for none in ("Resume Received", "Applied", "On Hold", "Rejected", "Withdrawn by Candidate"):
        assert m(ingenium_stage=none) == (), none
    assert m(finai_stage=models.STAGE_INTERVIEW) == ("evaluation_at",)
    assert m(finai_stage=models.STAGE_HIRED) == ("hire_at", "joined_at")


def test_a_date_is_set_once_and_only_moves_earlier():
    a = Application(id="x", candidate_id="c", job_id="j", stage="OFFER")
    assert rs.record_milestones(a, D(20), finai_stage="OFFER") == ["offer_at"]
    assert rs.record_milestones(a, D(25), finai_stage="OFFER") == []  # later: kept
    assert a.offer_at == D(20)
    assert rs.record_milestones(a, D(18), finai_stage="OFFER") == ["offer_at"]  # history arriving late
    assert a.offer_at == D(18)


@pytest.fixture()
def env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'dates.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    db = factory()
    hr = User(id=str(uuid.uuid4()), email="hr@example.com", name="HR", role=HR_ADMIN)
    db.add(hr)
    db.commit()

    def _db():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[deps.get_current_user] = lambda: hr
    yield TestClient(app), db, hr
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


def add(db, hr, title, name, stage, opened, **dates):
    role = Role(id=str(uuid.uuid4()), title=title, created_by=hr.id, status="open", created_at=opened)
    cand = Candidate(id=str(uuid.uuid4()), name=name, email=f"{uuid.uuid4().hex[:6]}@x.example")
    db.add_all([role, cand])
    db.flush()
    a = Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=role.id, stage=stage, created_at=opened + timedelta(days=1), **dates)
    db.add(a)
    db.commit()
    return a


def test_dashboard_rows_carry_every_date_and_sort_by_them(env):
    c, db, hr = env
    add(db, hr, "AI-ML Engineer", "Het Shah", "HIRED", D(1), evaluation_at=D(3), offer_at=D(8), hire_at=D(9), joined_at=D(20))
    add(db, hr, "QA Engineer", "Riya", "OFFER", D(2), evaluation_at=D(4), offer_at=D(6))
    add(db, hr, "Designer", "Kiran", "APPLIED", D(5))
    body = c.get("/api/v1/recruitment/applications", params={"sort": "offer_at", "order": "asc"}).json()
    names = [i["candidate"]["name"] for i in body["items"]]
    assert names == ["Riya", "Het Shah", "Kiran"]  # earliest offer first, none last
    het = body["items"][1]
    assert het["job"]["opened_at"].startswith("2026-10-01")
    assert het["created_at"].startswith("2026-10-02")
    assert {k: (v or "")[:10] for k, v in het["dates"].items()} == {
        "evaluation_at": "2026-10-03", "offer_at": "2026-10-08", "hire_at": "2026-10-09", "joined_at": "2026-10-20"}
    assert body["items"][2]["dates"] == {"evaluation_at": None, "offer_at": None, "hire_at": None, "joined_at": None}
    for key in ("opened_at", "evaluation_at", "hire_at", "joined_at"):
        assert c.get("/api/v1/recruitment/applications", params={"sort": key}).status_code == 200
    assert c.get("/api/v1/recruitment/applications", params={"sort": "nope"}).status_code == 422


def test_finai_stage_moves_stamp_dates(env):
    _, db, hr = env
    a = add(db, hr, "Role", "Asha", "APPLIED", D(1))
    rs.transition_stage(db, a, models.STAGE_SCREENING, actor_type=rs.ACTOR_HR, actor_user=hr)
    db.commit()
    assert a.evaluation_at is not None and a.offer_at is None


def test_backfill_uses_finai_timeline_and_ingenium_history(env):
    _, db, hr = env
    a = add(db, hr, "Role", "Dana", "HIRED", D(1))
    db.add(models.CandidateActivity(id=str(uuid.uuid4()), candidate_id=a.candidate_id, application_id=a.id, job_id=a.job_id,
                                    event_type="candidate.offer_created", actor_type="hr", summary="Stage set to Offer in Ingenium",
                                    payload={"from": "INTERVIEW", "to": "OFFER", "source": "ingenium"}, created_at=D(10)))
    db.commit()
    spec = importlib.util.spec_from_file_location("bf", Path(__file__).resolve().parents[1] / "scripts" / "backfill_stage_dates.py")
    bf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bf)
    history = [{"finai_application_id": a.id, "to_stage": "Interview", "created_at": "2026-10-05T08:00:00+00:00"},
               {"finai_application_id": a.id, "to_stage": "Hired", "created_at": "2026-10-21T08:00:00+00:00"},
               {"finai_application_id": "unknown", "to_stage": "Hired", "created_at": "2026-10-21T08:00:00+00:00"}]
    result = bf.backfill(db, history)
    assert result == {"applications": 1, "dates_set": {"evaluation_at": 1, "offer_at": 1, "hire_at": 1, "joined_at": 1}}
    got = {k: getattr(a, k).date().isoformat() for k in rs.MILESTONES}
    assert got == {"evaluation_at": "2026-10-05", "offer_at": "2026-10-10", "hire_at": "2026-10-21", "joined_at": "2026-10-21"}
