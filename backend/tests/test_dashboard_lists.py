"""Recruitment dashboard tiles -> their complete candidate lists
(GET /recruitment/applications?group=...). Each list must match the tile the
dashboard computes from GET /recruitment/jobs pipelines, across positions."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.api import deps
from app.database import get_db
from app.main import app
from app.models import HIRING_MANAGER, HR_ADMIN, Application, Candidate, Role, User

STAGES = ["APPLIED", "SCREENING", "SHORTLISTED", "INTERVIEW", "OFFER", "HIRED", "HIRED", "REJECTED"]


@pytest.fixture()
def SessionFactory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'dash.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()


def make_user(db, role=HR_ADMIN):
    u = User(id=str(uuid.uuid4()), email=f"{role}-{uuid.uuid4().hex[:6]}@example.com", name="U", role=role)
    db.add(u)
    db.commit()
    return u


def seed(db, owner):
    """Two claimed positions with candidates in every stage, plus an unclaimed
    agent-created role whose candidate must never appear."""
    jobs = []
    for title in ("Backend Engineer", "HR Manager"):
        job = Role(id=str(uuid.uuid4()), title=title, created_by=owner.id, status="open")
        db.add(job)
        jobs.append(job)
    unclaimed = Role(id=str(uuid.uuid4()), title="Auto-created role", created_by=None, status="open")
    db.add(unclaimed)
    db.flush()
    for i, stage in enumerate(STAGES):
        for job in (*jobs, unclaimed):
            cand = Candidate(id=str(uuid.uuid4()), name=f"{stage.title()} {job.title} {i}", email=f"c{i}-{uuid.uuid4().hex[:4]}@x.example", skills=["Python"])
            db.add(cand)
            db.flush()
            db.add(Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=job.id, stage=stage, match_score=50 + i))
    db.commit()
    return jobs


@pytest.fixture()
def client(SessionFactory):
    db = SessionFactory()
    holder = {"user": make_user(db)}
    seed(db, holder["user"])

    def _db():
        s = SessionFactory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[deps.get_current_user] = lambda: holder["user"]
    yield TestClient(app), holder, db
    app.dependency_overrides.clear()
    db.close()


def tiles(c) -> dict:
    """What the dashboard shows, computed exactly as recruitment/page.tsx does."""
    jobs = c.get("/api/v1/recruitment/jobs").json()["jobs"]
    t = {"all": 0, "evaluating": 0, "outcomes": 0, "joined": 0}
    for j in jobs:
        p = j["pipeline"]
        t["all"] += j["total_candidates"]
        t["evaluating"] += p.get("SCREENING", 0) + p.get("SHORTLISTED", 0) + p.get("INTERVIEW", 0)
        t["outcomes"] += p.get("OFFER", 0) + p.get("HIRED", 0)
        t["joined"] += p.get("HIRED", 0)
    return t


def test_each_list_matches_its_tile_across_positions(client):
    c, _, _ = client
    counts = tiles(c)
    assert counts == {"all": 16, "evaluating": 6, "outcomes": 6, "joined": 4}
    for group, expected in counts.items():
        body = c.get("/api/v1/recruitment/applications", params={"group": group, "page_size": 100}).json()
        assert body["total"] == expected == len(body["items"]), group
        titles = {i["job"]["title"] for i in body["items"]}
        assert titles == {"Backend Engineer", "HR Manager"}  # both positions, never the unclaimed role
    joined = c.get("/api/v1/recruitment/applications", params={"group": "joined"}).json()["items"]
    assert {i["stage"] for i in joined} == {"HIRED"}
    outcomes = c.get("/api/v1/recruitment/applications", params={"group": "outcomes"}).json()["items"]
    assert {i["stage"] for i in outcomes} == {"OFFER", "HIRED"}


def test_rows_carry_candidate_position_stage_and_score(client):
    c, _, _ = client
    item = c.get("/api/v1/recruitment/applications", params={"group": "joined"}).json()["items"][0]
    assert set(item) >= {"id", "job_id", "stage", "candidate", "scores", "created_at", "job"}
    assert item["job"]["id"] == item["job_id"] and item["candidate"]["name"]


def test_search_sort_and_paging(client):
    c, _, _ = client
    hits = c.get("/api/v1/recruitment/applications", params={"q": "hr manager"}).json()
    assert hits["total"] == 8 and all(i["job"]["title"] == "HR Manager" for i in hits["items"])
    by_name = c.get("/api/v1/recruitment/applications", params={"sort": "name", "order": "asc", "page_size": 100}).json()["items"]
    names = [i["candidate"]["name"] for i in by_name]
    assert names == sorted(names)
    page1 = c.get("/api/v1/recruitment/applications", params={"page_size": 5, "page": 1}).json()
    page4 = c.get("/api/v1/recruitment/applications", params={"page_size": 5, "page": 4}).json()
    assert page1["total"] == 16 and len(page1["items"]) == 5 and len(page4["items"]) == 1
    assert c.get("/api/v1/recruitment/applications", params={"group": "nope"}).status_code == 422


def test_a_hiring_manager_sees_only_their_positions(client):
    c, holder, db = client
    manager = make_user(db, HIRING_MANAGER)
    own = Role(id=str(uuid.uuid4()), title="Manager's role", created_by=manager.id, status="open")
    db.add(own)
    cand = Candidate(id=str(uuid.uuid4()), name="Mine", email="mine@x.example", skills=[])
    db.add(cand)
    db.flush()
    db.add(Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=own.id, stage="HIRED"))
    db.commit()
    holder["user"] = manager
    counts = tiles(c)
    body = c.get("/api/v1/recruitment/applications", params={"group": "all"}).json()
    assert body["total"] == counts["all"] == 1
    assert body["items"][0]["candidate"]["name"] == "Mine"
