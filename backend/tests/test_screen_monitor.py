"""AI screen monitoring (services/screen_monitor.py), its endpoints and the
Ingenium bridge. The vision model is replaced by a deterministic stand-in;
the OCR fallback test uses the real Tesseract binary when it is installed."""
import io
import json
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import models
from app.api import deps
from app.config import settings
from app.database import Base, get_db
from app.integrations.ingenium import relay
from app.integrations.ingenium.models import LINK_APPLICATION, IngeniumLink, IngeniumOutbox
from app.models import HR_ADMIN, User
from app.services import screen_monitor as sm


def frame(text="Interview room", color="white", size=(1280, 720), fmt="JPEG") -> bytes:
    img = Image.new("RGB", size, color)
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, size[0], 40], fill="#202124")
    d.text((40, 100), text, fill="black")
    d.rectangle([40, 200, 400 + len(text) * 3, 260], fill="#3366cc")
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


CLEAN = frame("Fin AI interview - answering question 1")
CHEAT = frame("ChatGPT - here is the answer to your interview question", color="#f4f4f4", size=(1280, 720))


class FakeAnalyzer:
    """Flags frames whose top-left pixel is not pure white (CHEAT)."""

    def __init__(self, available=True):
        self.calls = 0
        self.available = available

    def __call__(self, img, jpeg, signals, question):
        self.calls += 1
        if not self.available:
            return None, "none"
        if img.getpixel((5, 300)) != (255, 255, 255):
            return {"cheating": True, "category": "ai_assistant", "confidence": 0.92,
                    "reason": "ChatGPT is open with the interview question."}, "fake:vision"
        return {"cheating": False, "category": None, "confidence": 0.1, "reason": "Only the interview app."}, "fake:vision"


@pytest.fixture
def db_factory(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "FRAME_DIR", str(tmp_path / "frames"))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    yield factory
    engine.dispose()


def make_session(db, status="in_progress"):
    s = models.ScreeningSession(
        id=uuid.uuid4().hex + uuid.uuid4().hex, email="dana@x.example", role_title="Backend Engineer",
        status=status, transcript=[{"role": "interviewer", "text": "How would you reverse a linked list?"}],
    )
    db.add(s)
    db.commit()
    return s


def age_last_check(db, session_id, seconds=11):
    last = db.query(models.ScreenCheck).filter_by(session_id=session_id).order_by(models.ScreenCheck.captured_at.desc()).first()
    last.captured_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    db.commit()


# ── Frames and verdicts ──────────────────────────────────────────────────

def test_frames_are_decoded_downscaled_and_non_images_refused():
    img, jpeg = sm.load_frame(frame(size=(2560, 1440), fmt="PNG"))
    assert max(img.size) == sm.MAX_FRAME_EDGE and jpeg[:2] == b"\xff\xd8"
    for bad in (b"", b"not an image", b"GIF89a" + b"\x00" * 50):
        with pytest.raises(sm.FrameRejected):
            sm.load_frame(bad)
    with pytest.raises(sm.FrameRejected):
        sm.load_frame(b"\xff\xd8" + b"\x00" * (sm.MAX_FRAME_BYTES + 1))


def test_same_screen_hashes_close_and_different_screens_far():
    a, _ = sm.load_frame(CLEAN)
    b, _ = sm.load_frame(sm.load_frame(CLEAN)[1])  # re-encoded
    c, _ = sm.load_frame(CHEAT)
    assert sm.hash_distance(sm.frame_hash(a), sm.frame_hash(b)) <= sm.UNCHANGED_DISTANCE
    assert sm.hash_distance(sm.frame_hash(a), sm.frame_hash(c)) > sm.UNCHANGED_DISTANCE


def test_model_replies_are_parsed_defensively():
    v = sm.parse_verdict('Sure: {"cheating": true, "category": "copy_paste", "confidence": 1.7, "reason": "x"}')
    assert (v["cheating"], v["category"], v["confidence"]) == (True, "copy_paste", 1.0)
    assert sm.parse_verdict('{"cheating": true, "category": "made_up", "confidence": 0.8}')["category"] == "other"
    assert sm.parse_verdict('{"cheating": true, "category": "none", "confidence": 0.9}')["cheating"] is False
    assert sm.parse_verdict("no json at all")["cheating"] is False


# ── Recording ────────────────────────────────────────────────────────────

def test_flagged_frames_are_kept_clear_ones_are_not(db_factory):
    db = db_factory()
    s = make_session(db)
    fake = FakeAnalyzer()
    clear = sm.record_check(db, s, CLEAN, turn_index=0, signals={}, analyzer=fake)
    assert clear.status == sm.STATUS_CLEAR and clear.frame_path is None
    age_last_check(db, s.id)
    flagged = sm.record_check(db, s, CHEAT, turn_index=1, signals={"events": ["paste_attempt"]}, analyzer=fake)
    assert flagged.status == sm.STATUS_FLAGGED and flagged.category == "ai_assistant"
    assert os.path.exists(flagged.frame_path) and flagged.client_signals == {"events": ["paste_attempt"]}


def test_an_unchanged_screen_is_not_reanalyzed_or_double_counted(db_factory):
    db = db_factory()
    s = make_session(db)
    fake = FakeAnalyzer()
    sm.record_check(db, s, CHEAT, turn_index=0, signals={}, analyzer=fake)
    age_last_check(db, s.id)
    same = sm.record_check(db, s, CHEAT, turn_index=0, signals={}, analyzer=fake)
    assert fake.calls == 1 and same.status == sm.STATUS_UNCHANGED and same.category == "ai_assistant"
    summary = sm.summarize(db, s.id)
    assert (summary["checks"], summary["flagged"]) == (2, 1)


def test_too_fast_closed_or_capped_sessions_are_refused(db_factory, monkeypatch):
    db = db_factory()
    s = make_session(db)
    fake = FakeAnalyzer()
    sm.record_check(db, s, CLEAN, turn_index=0, signals={}, analyzer=fake)
    with pytest.raises(sm.CheckRefused) as fast:
        sm.record_check(db, s, CHEAT, turn_index=0, signals={}, analyzer=fake)
    assert fast.value.status_code == 429
    done = make_session(db, status="completed")
    with pytest.raises(sm.CheckRefused) as closed:
        sm.record_check(db, done, CLEAN, turn_index=0, signals={}, analyzer=fake)
    assert closed.value.status_code == 409
    monkeypatch.setattr(sm, "MAX_CHECKS_PER_SESSION", 1)
    age_last_check(db, s.id)
    with pytest.raises(sm.CheckRefused) as capped:
        sm.record_check(db, s, CHEAT, turn_index=0, signals={}, analyzer=fake)
    assert capped.value.status_code == 429


def test_no_model_means_unchecked_and_the_next_frame_is_tried_again(db_factory):
    db = db_factory()
    s = make_session(db)
    down = FakeAnalyzer(available=False)
    assert sm.record_check(db, s, CHEAT, turn_index=0, signals={}, analyzer=down).status == sm.STATUS_UNCHECKED
    age_last_check(db, s.id)
    up = FakeAnalyzer()
    assert sm.record_check(db, s, CHEAT, turn_index=0, signals={}, analyzer=up).status == sm.STATUS_FLAGGED
    assert up.calls == 1  # not skipped as "unchanged" after an unchecked frame


def test_summary_and_brief(db_factory):
    db = db_factory()
    s = make_session(db)
    assert sm.summarize(db, s.id)["status"] == "not_enabled" and sm.brief(db, s.id) is None
    fake = FakeAnalyzer()
    sm.record_check(db, s, CLEAN, turn_index=0, signals={}, analyzer=fake)
    age_last_check(db, s.id)
    sm.record_check(db, s, CHEAT, turn_index=2, signals={}, analyzer=fake)
    summary = sm.summarize(db, s.id)
    assert summary["status"] == "flagged" and summary["flagged_turns"] == [2]
    assert summary["incidents"][0]["label"] == "AI assistant on screen" and summary["incidents"][0]["has_frame"]
    assert sm.brief(db, s.id) == {
        "status": "flagged", "checks": 2, "flagged": 1, "categories": {"AI assistant on screen": 1},
        "flagged_answers": [3], "first_reason": "ChatGPT is open with the interview question.",
    }


def test_analyzers_fall_back_gemini_then_groq_then_ocr(monkeypatch):
    calls = []

    def boom(name):
        def fn(*a, **k):
            calls.append(name)
            raise RuntimeError(f"{name} down")
        return fn

    monkeypatch.setattr(sm, "_gemini", boom("gemini"))
    monkeypatch.setattr(sm, "_groq", lambda jpeg, ctx: (calls.append("groq") or ({"cheating": False, "category": None, "confidence": 0.0, "reason": ""}, "groq:x")))
    img, jpeg = sm.load_frame(CLEAN)
    verdict, used = sm.analyze(img, jpeg, {}, None)
    assert calls == ["gemini", "groq"] and used == "groq:x"

    monkeypatch.setattr(sm, "_groq", boom("groq"))
    monkeypatch.setattr(sm, "_ocr", boom("ocr"))
    assert sm.analyze(img, jpeg, {}, None) == (None, "none")


@pytest.mark.skipif(not shutil.which(getattr(settings, "TESSERACT_CMD", None) or "tesseract"), reason="tesseract not installed")
def test_ocr_fallback_recognises_an_ai_assistant(monkeypatch):
    img = Image.new("RGB", (1000, 200), "white")
    ImageDraw.Draw(img).text((20, 80), "ChatGPT  chat.openai.com", fill="black")
    big = img.resize((3000, 600))
    verdict, used = sm._ocr(big)
    assert used == "ocr" and verdict["category"] == "ai_assistant"


# ── Endpoints ────────────────────────────────────────────────────────────

@pytest.fixture
def client(db_factory, monkeypatch):
    from app.api import interview, screening

    fake = FakeAnalyzer()
    monkeypatch.setattr(sm, "analyze", fake)
    app = FastAPI()
    app.include_router(screening.router, prefix="/api/v1")
    app.include_router(interview.router, prefix="/api/v1")

    def _db():
        db = db_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    app.state.limiter = interview.limiter
    return TestClient(app), app


def post_frame(c, session_id, data, turn=0, signals=None):
    return c.post(
        "/api/v1/screening/screen-check",
        data={"session_id": session_id, "turn_index": str(turn), "signals": json.dumps(signals or {})},
        files={"frame": ("frame.jpg", data, "image/jpeg")},
    )


def test_candidate_posts_frames_and_hr_reads_the_flags(client, db_factory, monkeypatch):
    c, app = client
    db = db_factory()
    s = make_session(db)

    assert post_frame(c, "nope", CLEAN).status_code == 404
    ok = post_frame(c, s.id, CLEAN).json()
    assert ok == {"status": "clear", "flagged": False, "label": None, "next_in_seconds": 10}
    assert post_frame(c, s.id, CHEAT).status_code == 429  # too soon
    age_last_check(db, s.id)
    flagged = post_frame(c, s.id, CHEAT, turn=1, signals={"events": ["paste_attempt"]}).json()
    assert flagged["flagged"] is True and flagged["label"] == "AI assistant on screen"
    assert "reason" not in flagged  # the reasoning is for HR, not the candidate
    age_last_check(db, s.id)
    assert post_frame(c, s.id, b"not an image").status_code == 400

    # HR only (as in production: development mode signs in a dev user).
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert c.get(f"/api/v1/interview/{s.id}/screen-checks").status_code == 401
    assert c.get(f"/api/v1/interview/{s.id}/screen-checks/x/frame").status_code == 401
    app.dependency_overrides[deps.get_current_user] = lambda: User(id="hr", email="hr@x.com", role=HR_ADMIN, name="HR")
    summary = c.get(f"/api/v1/interview/{s.id}/screen-checks").json()
    assert summary["status"] == "flagged" and summary["flagged"] == 1 and summary["flagged_turns"] == [1]
    incident = summary["incidents"][0]
    img = c.get(f"/api/v1/interview/{s.id}/screen-checks/{incident['id']}/frame")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    other = make_session(db)
    assert c.get(f"/api/v1/interview/{other.id}/screen-checks/{incident['id']}/frame").status_code == 404
    assert c.get(f"/api/v1/interview/{other.id}/screen-checks").json()["status"] == "not_enabled"


def test_frames_are_refused_once_the_interview_is_over(client, db_factory):
    c, _ = client
    db = db_factory()
    s = make_session(db, status="completed")
    assert post_frame(c, s.id, CLEAN).status_code == 409


# ── Ingenium bridge ──────────────────────────────────────────────────────

@pytest.fixture
def bridge_on(monkeypatch):
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_ENABLED", True)
    monkeypatch.setattr(settings, "INGENIUM_INTEGRATION_SECRET", "s" * 40)
    monkeypatch.setattr(settings, "INGENIUM_ORG_IDS", "7")
    monkeypatch.setattr(settings, "INGENIUM_EVENTS_URL", "https://ingenium.test/events")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://finai.test")


def linked_application_with_session(db):
    s = make_session(db)
    role = models.Role(id=str(uuid.uuid4()), title=f"Role {uuid.uuid4().hex[:6]}", status="open")
    cand = models.Candidate(id=str(uuid.uuid4()), email="dana@x.example", name="Dana Lee")
    db.add_all([role, cand])
    db.flush()
    app = models.Application(id=str(uuid.uuid4()), candidate_id=cand.id, job_id=role.id,
                             stage=models.STAGE_APPLIED, screening_session_id=s.id)
    db.add(app)
    db.add(IngeniumLink(entity_type=LINK_APPLICATION, external_org_id=7, external_id=21, local_id=app.id))
    db.commit()
    return app, s


def test_a_flag_reaches_ingenium_once_with_the_snapshot(bridge_on, db_factory):
    db = db_factory()
    app, s = linked_application_with_session(db)
    fake = FakeAnalyzer()
    sm.record_check(db, s, CLEAN, turn_index=0, signals={}, analyzer=fake)
    assert relay.detect_integrity_flags(db) == 0  # clean so far: nothing to tell

    age_last_check(db, s.id)
    sm.record_check(db, s, CHEAT, turn_index=1, signals={}, analyzer=fake)
    assert relay.detect_integrity_flags(db) == 1
    assert relay.detect_integrity_flags(db) == 0  # once per interview
    row = db.query(IngeniumOutbox).filter_by(event_type="candidate.integrity_flagged").one()
    data = row.payload["data"]
    assert data["ingenium_application_id"] == 21
    assert data["activity"]["summary"].startswith("AI screen check flagged possible cheating: AI assistant on screen")
    assert data["snapshot"]["screening"]["screen_integrity"]["flagged"] == 1
    assert data["snapshot"]["screening"]["screen_integrity"]["flagged_answers"] == [2]


def test_snapshot_without_screen_sharing_is_unchanged(bridge_on, db_factory):
    db = db_factory()
    app, s = linked_application_with_session(db)
    snap = relay.snapshot(db, db.get(models.Application, app.id))
    assert snap["screening"]["screen_integrity"] is None
    assert set(snap["screening"]) == {"status", "verdict", "score", "screen_integrity"}


def test_gemini_vision_uses_v1beta_and_groq_fallback_is_throttled(monkeypatch):
    """Gemini vision needs API v1beta (v1 rejects system instructions), and the
    Groq fallback - the interviewer's provider - runs at most once a minute."""
    import time
    from types import SimpleNamespace

    client = sm._gemini_vision_client("test-key")
    assert client._api_client._http_options.api_version == "v1beta"

    calls = []
    monkeypatch.setattr(sm, "_groq_next_allowed", 0.0)
    from app.services import key_manager as km

    monkeypatch.setattr(km.key_manager, "get_next_key", lambda provider: SimpleNamespace(api_key="k"))

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"choices": [{"message": {"content": '{"cheating": false, "category": "none"}'}}]}

    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: calls.append(1) or Resp())
    sm._groq(b"jpeg", "")
    try:
        sm._groq(b"jpeg", "")
        raise AssertionError("second Groq call within a minute should be refused")
    except RuntimeError as exc:
        assert "rate-limited" in str(exc)
    assert len(calls) == 1
    monkeypatch.setattr(sm, "_groq_next_allowed", time.monotonic() - 1)
    sm._groq(b"jpeg", "")
    assert len(calls) == 2
