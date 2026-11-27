"""Per-app roles pushed by the OpenEyes admin console: stored, applied to an
existing user at once, re-applied at sign-in, and the push endpoint refuses
anything without the shared secret or forwarded by nginx."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.config import settings
from app.database import get_db
from app.main import app
from app.services import admin_console_role

SECRET = "test-push-secret"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_CONSOLE_ROLES_FILE", str(tmp_path / "roles.json"))
    monkeypatch.setattr(settings, "APP_ROLE_PUSH_SECRET", SECRET)
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override
    try:
        yield TestClient(app), Session
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _push(c, body, **headers):
    return c.post("/api/v1/auth/admin-console-role", json=body, headers={"X-App-Role-Secret": SECRET, **headers})


def test_push_updates_an_existing_user_and_is_remembered(client):
    c, Session = client
    with Session() as s:
        s.add(models.User(id=str(uuid.uuid4()), email="p@example.com", role=models.RECRUITER))
        s.commit()
    r = _push(c, {"email": "P@Example.com", "role": "interviewer"})
    assert r.status_code == 200 and r.json()["userUpdated"] is True
    with Session() as s:
        assert s.query(models.User).filter_by(email="p@example.com").one().role == "interviewer"
    assert admin_console_role.pinned_role("p@example.com") == "interviewer"


def test_pinned_role_is_applied_at_sign_in_even_before_first_login(client):
    c, _ = client
    assert _push(c, {"email": "new@example.com", "role": "hiring_manager"}).json()["userUpdated"] is False
    user = models.User(email="new@example.com", role=models.RECRUITER)
    assert admin_console_role.apply(user) is True and user.role == "hiring_manager"


def test_null_unpins(client):
    c, _ = client
    _push(c, {"email": "p@example.com", "role": "hr_admin"})
    _push(c, {"email": "p@example.com", "role": None})
    assert admin_console_role.pinned_role("p@example.com") is None


def test_refuses_without_secret_bad_role_or_via_nginx(client):
    c, _ = client
    assert c.post("/api/v1/auth/admin-console-role", json={"email": "p@example.com", "role": "hr_admin"}).status_code == 403
    assert _push(c, {"email": "p@example.com", "role": "teamlead"}).status_code == 400
    assert _push(c, {"email": "p@example.com", "role": "hr_admin"}, **{"X-Forwarded-For": "1.2.3.4"}).status_code == 403
