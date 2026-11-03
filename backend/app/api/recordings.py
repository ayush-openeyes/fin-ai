"""Interview recordings: uploaded chunk by chunk by the candidate's browser
during an invited AI interview, played back by HR from the interview report.

Candidate side (no login — the invite session id is the capability, the same
trust model as every other interview endpoint): the browser only records
after the candidate has agreed to recording, which is required to start.
HR side: listing and playback need recruitment view permission; the player
gets a 15-minute signed link because <video src> cannot send a token.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from .. import models
from ..config import settings
from ..database import get_db
from ..rate_limit import limiter
from ..services import recordings as rec
from .deps import get_current_user

router = APIRouter()
MAX_CHUNK_BYTES = 50 * 1024 * 1024


def _kind(kind: str) -> str:
    if kind not in rec.KINDS:
        raise HTTPException(status_code=404, detail="Unknown recording kind.")
    return kind


def _row(db: Session, session_id: str, kind: str) -> models.InterviewRecording | None:
    return (
        db.query(models.InterviewRecording)
        .filter(models.InterviewRecording.session_id == session_id, models.InterviewRecording.kind == kind)
        .first()
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _recording_closed(session: models.ScreeningSession, row: models.InterviewRecording) -> bool:
    """True once the interview was completed more than the grace period ago,
    or the recording has run past the maximum length."""
    now = datetime.now(timezone.utc)
    completed = _aware(session.completed_at)
    if session.status == "completed" and completed is not None:
        if (now - completed).total_seconds() > settings.RECORDINGS_GRACE_SECONDS:
            return True
    started = _aware(row.created_at)
    return started is not None and (now - started).total_seconds() > settings.RECORDINGS_MAX_MINUTES * 60


@router.post("/interview/{session_id}/recordings/{kind}/chunk")
@limiter.limit("120/minute")
async def upload_chunk(
    request: Request,
    session_id: str,
    kind: str,
    seq: int = Query(..., ge=0),
    db: Session = Depends(get_db),
):
    """Append chunk `seq` (0, 1, 2, ...) to this session's recording. Chunks
    must arrive in order; a repeat of one already stored is acknowledged and
    ignored, so the browser can retry safely."""
    kind = _kind(kind)
    session = db.get(models.ScreeningSession, session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found.")
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="Empty chunk.")
    if len(body) > MAX_CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="Chunk too large.")

    row = _row(db, session_id, kind)
    if row is None:
        if seq != 0:
            raise HTTPException(status_code=409, detail="Recording must start at chunk 0.")
        row = models.InterviewRecording(
            id=str(uuid.uuid4()),
            session_id=session_id,
            kind=kind,
            path=rec.recording_path(session, kind),
            mime_type=(request.headers.get("content-type") or "video/webm").split(";")[0],
            consent_at=datetime.now(timezone.utc),
        )
        db.add(row)
        db.flush()
    if row.status == "expired" or not row.path:
        raise HTTPException(status_code=410, detail="This recording has expired.")
    if _recording_closed(session, row):
        if row.status == "recording":
            row.status = "complete"
            row.completed_at = row.completed_at or datetime.now(timezone.utc)
            db.commit()
        raise HTTPException(status_code=409, detail="This interview has ended; the recording is closed.")
    if seq < row.next_seq:
        return {"status": "duplicate", "next_seq": row.next_seq}
    if seq > row.next_seq:
        raise HTTPException(status_code=409, detail=f"Expected chunk {row.next_seq}.")
    if row.size_bytes + len(body) > settings.RECORDINGS_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Recording exceeds the maximum allowed size.")

    os.makedirs(os.path.dirname(row.path), exist_ok=True)
    with open(row.path, "ab") as out:
        out.write(body)
    row.size_bytes += len(body)
    row.next_seq = seq + 1
    row.status = "recording"
    db.commit()
    return {"status": "stored", "next_seq": row.next_seq}


@router.post("/interview/{session_id}/recordings/{kind}/finish")
@limiter.limit("30/minute")
def finish_recording(
    request: Request,
    session_id: str,
    kind: str,
    complete: bool = Query(True),
    db: Session = Depends(get_db),
):
    """Mark the recording finished: complete (interview ended normally) or
    incomplete (left early). What was uploaded is kept either way."""
    row = _row(db, session_id, _kind(kind))
    if row is None:
        raise HTTPException(status_code=404, detail="No recording for this interview.")
    if row.status != "expired":
        row.status = "complete" if complete else "incomplete"
        row.completed_at = datetime.now(timezone.utc)
        db.commit()
    return {"status": row.status, "size_bytes": row.size_bytes}


def _require_hr(user: models.User) -> None:
    from ..services import recruitment_service as rs

    rs.require_permission(user, rs.ACTION_VIEW)


@router.get("/interview/{session_id}/recordings")
def list_recordings(
    session_id: str, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)
):
    """HR: the recordings of one interview, each with a playback link."""
    _require_hr(user)
    rows = (
        db.query(models.InterviewRecording)
        .filter(models.InterviewRecording.session_id == session_id)
        .order_by(models.InterviewRecording.kind)
        .all()
    )
    out = []
    for r in rows:
        playable = r.status != "expired" and bool(r.path) and os.path.exists(r.path or "")
        out.append({
            "kind": r.kind,
            "status": r.status,
            "size_bytes": r.size_bytes,
            "mime_type": r.mime_type,
            "file_name": os.path.basename(r.path) if r.path else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
            "consent_at": r.consent_at.isoformat() if r.consent_at else None,
            "url": (
                f"/api/v1/interview/{session_id}/recordings/{r.kind}/file?token={rec.sign_link(session_id, r.kind)}"
                if playable
                else None
            ),
        })
    return {"recordings": out, "retention_days": settings.RECORDINGS_RETENTION_DAYS}


@router.get("/interview/{session_id}/recordings/{kind}/file")
def recording_file(session_id: str, kind: str, token: str = Query(...), db: Session = Depends(get_db)):
    """The video, for a signed link from list_recordings. Supports range
    requests, so the player can seek."""
    kind = _kind(kind)
    if not rec.verify_link(session_id, kind, token):
        raise HTTPException(status_code=403, detail="This link has expired. Reopen the report.")
    row = _row(db, session_id, kind)
    if row is None or not row.path or not os.path.exists(row.path):
        raise HTTPException(status_code=404, detail="Recording not found.")
    return FileResponse(
        row.path,
        media_type=row.mime_type or "video/webm",
        filename=os.path.basename(row.path),
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store"},
    )
