"""Interview recordings on this server: where they go, how they are signed for
playback, and the retention clean-up. The HTTP side is api/recordings.py."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .. import models
from ..config import settings

KINDS = ("camera", "screen")
LINK_TTL_SECONDS = 15 * 60


def recording_path(session: models.ScreeningSession, kind: str, when: datetime | None = None) -> str:
    """<RECORDINGS_DIR>/<YYYY-MM-DD>/<email-name>-<session8>-<kind>.webm —
    readable in a file listing, unique per session and kind."""
    when = when or datetime.now(timezone.utc)
    local = re.sub(r"[^a-z0-9]+", "-", (session.email or "candidate").split("@")[0].lower()).strip("-")
    name = f"{local or 'candidate'}-{session.id[:8]}-{kind}.webm"
    return os.path.join(settings.RECORDINGS_DIR, when.strftime("%Y-%m-%d"), name)


def _key() -> bytes:
    # The same key that signs HR access tokens (api/auth.py), under its own
    # context string so a playback link can never be used as a login token.
    from ..api.auth import _JWT_SIGNING_KEY

    return hashlib.sha256(f"recording-link:{_JWT_SIGNING_KEY}".encode()).digest()


def sign_link(session_id: str, kind: str, now: float | None = None) -> str:
    """A short-lived token for <video src>, which cannot send an auth header."""
    expires = int((now or time.time()) + LINK_TTL_SECONDS)
    mac = hmac.new(_key(), f"{session_id}:{kind}:{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{mac}"


def verify_link(session_id: str, kind: str, token: str, now: float | None = None) -> bool:
    try:
        expires_s, mac = token.split(".", 1)
        expires = int(expires_s)
    except ValueError:
        return False
    if expires < (now or time.time()):
        return False
    good = hmac.new(_key(), f"{session_id}:{kind}:{expires}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, mac)


def purge_expired(db: Session, now: datetime | None = None) -> int:
    """Delete recording files older than the retention period. The row stays,
    marked expired, as the record that the interview was recorded."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=settings.RECORDINGS_RETENTION_DAYS)
    removed = 0
    rows = (
        db.query(models.InterviewRecording)
        .filter(models.InterviewRecording.status != "expired")
        .filter(models.InterviewRecording.created_at < cutoff)
        .all()
    )
    for row in rows:
        if row.path and os.path.exists(row.path):
            os.remove(row.path)
            removed += 1
        row.path = None
        row.status = "expired"
    if rows:
        db.commit()
    return removed
