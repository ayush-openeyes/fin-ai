"""Interview recordings (api/recordings.py, services/recordings.py): chunked
upload by the candidate's browser, HR listing and signed playback, retention."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.api import deps
from app.config import settings
from app.database import Base, get_db
from app.models import HR_ADMIN, User
from app.services import recordings as rec


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "RECORDINGS_DIR", str(tmp_path / "recordings"))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    yield factory
    engine.dispose()


@pytest.fixture
def client(db_factory):
    from app.api import recordings

    app = FastAPI()
    app.include_router(recordings.router, prefix="/api/v1")

    def _db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    app.state.limiter = recordings.limiter
    return TestClient(app), app


class _Ref:
    def __init__(self, id):
        self.id = id


def make_session(db, email="Ayush.Singh@example.test"):
    sid = uuid.uuid4().hex
    db.add(models.ScreeningSession(id=sid, email=email, role_title="AI Backend Engineer", status="in_progress"))
    db.commit()
    return _Ref(sid)


def chunk(c, sid, kind, seq, data):
    return c.post(
        f"/api/v1/interview/{sid}/recordings/{kind}/chunk?seq={seq}",
        content=data,
        headers={"Content-Type": "video/webm;codecs=vp8,opus"},
    )


def as_hr(app):
    app.dependency_overrides[deps.get_current_user] = lambda: User(id="hr", email="hr@x.com", role=HR_ADMIN, name="HR")


def test_chunks_are_appended_in_order_into_a_readable_folder(client, db_factory):
    c, _ = client
    s = make_session(db_factory())

    assert chunk(c, s.id, "camera", 1, b"late").status_code == 409  # must start at 0
    assert chunk(c, s.id, "camera", 0, b"AAA").json() == {"status": "stored", "next_seq": 1}
    assert chunk(c, s.id, "camera", 1, b"BBB").json()["next_seq"] == 2
    assert chunk(c, s.id, "camera", 1, b"BBB").json() == {"status": "duplicate", "next_seq": 2}  # retry
    assert chunk(c, s.id, "camera", 3, b"gap").status_code == 409
    assert chunk(c, s.id, "screen", 0, b"SCREEN").status_code == 200

    db = db_factory()
    cam = db.query(models.InterviewRecording).filter_by(session_id=s.id, kind="camera").one()
    assert open(cam.path, "rb").read() == b"AAABBB"
    assert cam.size_bytes == 6 and cam.mime_type == "video/webm" and cam.consent_at is not None
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert cam.path == os.path.join(settings.RECORDINGS_DIR, day, f"ayush-singh-{s.id[:8]}-camera.webm")

    assert c.post(f"/api/v1/interview/{s.id}/recordings/camera/finish").json()["status"] == "complete"
    assert c.post(f"/api/v1/interview/{s.id}/recordings/screen/finish?complete=false").json()["status"] == "incomplete"


def test_bad_requests_are_refused(client, db_factory):
    c, _ = client
    s = make_session(db_factory())
    assert chunk(c, "nope", "camera", 0, b"x").status_code == 404
    assert chunk(c, s.id, "audio", 0, b"x").status_code == 404
    assert chunk(c, s.id, "camera", 0, b"").status_code == 400
    assert c.post(f"/api/v1/interview/{s.id}/recordings/camera/finish").status_code == 404


def test_hr_lists_and_plays_with_a_signed_link_only(client, db_factory, monkeypatch):
    c, app = client
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")  # as deployed: no dev user
    s = make_session(db_factory())
    chunk(c, s.id, "camera", 0, b"0123456789")
    c.post(f"/api/v1/interview/{s.id}/recordings/camera/finish")

    assert c.get(f"/api/v1/interview/{s.id}/recordings").status_code == 401
    as_hr(app)
    listed = c.get(f"/api/v1/interview/{s.id}/recordings").json()
    assert listed["retention_days"] == 180
    [cam] = listed["recordings"]
    assert cam["kind"] == "camera" and cam["status"] == "complete" and cam["size_bytes"] == 10
    assert cam["file_name"].endswith("-camera.webm")

    video = c.get(cam["url"])
    assert video.status_code == 200 and video.content == b"0123456789"
    assert video.headers["content-type"].startswith("video/webm")
    part = c.get(cam["url"], headers={"Range": "bytes=2-5"})
    assert part.status_code == 206 and part.content == b"2345"  # the player can seek

    base = cam["url"].split("?")[0]
    assert c.get(base + "?token=0.bad").status_code == 403
    assert c.get(f"/api/v1/interview/{s.id}/recordings/screen/file?token={cam['url'].split('token=')[1]}").status_code == 403


def test_links_expire_and_are_bound_to_session_and_kind():
    token = rec.sign_link("s1", "camera", now=1000)
    assert rec.verify_link("s1", "camera", token, now=1000 + 60)
    assert not rec.verify_link("s1", "camera", token, now=1000 + rec.LINK_TTL_SECONDS + 1)
    assert not rec.verify_link("s2", "camera", token, now=1000)
    assert not rec.verify_link("s1", "screen", token, now=1000)
    assert not rec.verify_link("s1", "camera", "garbage", now=1000)


def test_retention_deletes_old_files_and_keeps_the_record(client, db_factory):
    c, app = client
    db = db_factory()
    old, new = make_session(db), make_session(db, email="new@example.test")
    chunk(c, old.id, "camera", 0, b"old")
    chunk(c, new.id, "camera", 0, b"new")
    row = db.query(models.InterviewRecording).filter_by(session_id=old.id).one()
    row.created_at = datetime.now(timezone.utc) - timedelta(days=181)
    db.commit()
    old_path = row.path

    assert rec.purge_expired(db) == 1
    assert not os.path.exists(old_path)
    kept = db.query(models.InterviewRecording).filter_by(session_id=new.id).one()
    assert os.path.exists(kept.path)
    db.refresh(row)
    assert row.status == "expired" and row.path is None

    as_hr(app)
    [listed] = c.get(f"/api/v1/interview/{old.id}/recordings").json()["recordings"]
    assert listed["status"] == "expired" and listed["url"] is None
    assert chunk(c, old.id, "camera", 1, b"more").status_code == 410


def test_no_recording_after_the_interview_ends_or_past_the_maximum(client, db_factory, monkeypatch):
    """A tab left open after the interview must not keep recording."""
    c, _ = client
    db = db_factory()
    s = make_session(db)
    assert chunk(c, s.id, "camera", 0, b"a").status_code == 200

    session = db.get(models.ScreeningSession, s.id)
    session.status = "completed"
    session.completed_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    db.commit()
    assert chunk(c, s.id, "camera", 1, b"b").status_code == 200  # within the grace period

    session.completed_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.commit()
    late = chunk(c, s.id, "camera", 2, b"c")
    assert late.status_code == 409
    row = db_factory().query(models.InterviewRecording).filter_by(session_id=s.id, kind="camera").one()
    assert row.status == "complete" and row.size_bytes == 2  # closed, nothing more appended

    # A recording that has run past the maximum is closed even mid-interview.
    other = make_session(db_factory())
    assert chunk(c, other.id, "screen", 0, b"x").status_code == 200
    rdb = db_factory()
    rec_row = rdb.query(models.InterviewRecording).filter_by(session_id=other.id).one()
    rec_row.created_at = datetime.now(timezone.utc) - timedelta(minutes=121)
    rdb.commit()
    assert chunk(c, other.id, "screen", 1, b"y").status_code == 409
