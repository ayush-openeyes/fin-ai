"""Apply one event Ingenium sent to Fin AI.

Nothing here re-implements recruitment logic. Each action goes through the
same code a recruiter's click in Fin AI's own panel does — the resume upload
pipeline, trigger_fraud_scan, send_screening_invite — attributed to a
dedicated service user, so every guard those paths already enforce (closed
jobs, duplicate scans, one live screening session, the activity timeline)
applies unchanged.

Ingenium is the system of record for the candidate's stage; a stage it sends
is mirrored onto the linked Fin AI application. Fin AI never sends a stage
back as a decision, only results for a person in Ingenium to act on.
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ... import models
from ...config import settings
from ...models import Application, Candidate, ResumeBatch, ResumeUpload, Role, User
from ...services import recruitment_service as rs
from ...services.upload_safety import MAX_UPLOAD_BYTES, safe_filename
from . import contract
from .models import (
    LINK_APPLICATION,
    LINK_INTERVIEW,
    LINK_JOB,
    LINK_UPLOAD,
    IngeniumInboundEvent,
    IngeniumLink,
)

from ...field_crypto import lookup_key

logger = logging.getLogger(__name__)


class Rejected(Exception):
    """A well-formed event that cannot apply. 4xx statuses tell Ingenium not
    to retry; anything else surfaces as a 5xx and is retried."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def allowed_org_ids() -> frozenset:
    return frozenset(int(p) for p in settings.INGENIUM_ORG_IDS.split(",") if p.strip().isdigit())


#: A shorter secret is treated as unset: an HMAC key is only as strong as its
#: length, and a placeholder like "changeme" must not switch the bridge on.
MIN_SECRET_LENGTH = 32


def is_active() -> bool:
    return bool(
        settings.INGENIUM_INTEGRATION_ENABLED
        and len(settings.INGENIUM_INTEGRATION_SECRET or "") >= MIN_SECRET_LENGTH
        and allowed_org_ids()
    )


def events_url_allowed() -> bool:
    """https:// anywhere; http:// only to loopback unless explicitly allowed."""
    from urllib.parse import urlsplit

    parsed = urlsplit(settings.INGENIUM_EVENTS_URL or "")
    if parsed.scheme == "https":
        return True
    if parsed.scheme != "http":
        return False
    return settings.INGENIUM_ALLOW_PLAIN_HTTP or parsed.hostname in {"127.0.0.1", "localhost", "::1"}


# ── Links ────────────────────────────────────────────────────────────────

def get_link(db: Session, entity: str, org_id: int, external_id: int) -> Optional[IngeniumLink]:
    return db.query(IngeniumLink).filter(
        IngeniumLink.entity_type == entity,
        IngeniumLink.external_org_id == org_id,
        IngeniumLink.external_id == external_id,
    ).first()


def set_link(db: Session, entity: str, org_id: int, external_id: int, local_id: str) -> IngeniumLink:
    link = get_link(db, entity, org_id, external_id)
    if link is None:
        link = IngeniumLink(entity_type=entity, external_org_id=org_id, external_id=external_id, local_id=local_id)
        db.add(link)
    else:
        link.local_id = local_id
    db.flush()
    return link


# ── Service user ─────────────────────────────────────────────────────────

def service_user(db: Session) -> User:
    email = settings.INGENIUM_SERVICE_USER_EMAIL
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        user = User(id=str(uuid.uuid4()), email=email, name="Ingenium (integration)", role=models.HR_ADMIN)
        db.add(user)
        db.flush()
    return user


# ── Jobs ─────────────────────────────────────────────────────────────────

def _jd_text(job: Dict[str, Any]) -> str:
    parts = [str(job.get("description") or "").strip()]
    requirements = [str(r).strip() for r in (job.get("requirements") or []) if str(r).strip()]
    if requirements:
        parts.append("Requirements:\n" + "\n".join(f"- {r}" for r in requirements))
    return "\n\n".join(p for p in parts if p)


def _free_title(db: Session, wanted: str, job_id: int, keep_role_id: Optional[str]) -> str:
    """roles.title is globally unique here (the agents key roles by title), so
    an Ingenium job whose title is already taken gets a stable suffix rather
    than overwriting or colliding with someone else's role."""
    for title in (wanted, f"{wanted} (Ingenium #{job_id})"):
        clash = db.query(Role).filter(Role.title == title).first()
        if clash is None or clash.id == keep_role_id:
            return title
    return f"{wanted} (Ingenium #{job_id}-{uuid.uuid4().hex[:6]})"


def _version(data: Dict[str, Any]) -> Optional[int]:
    try:
        return int(data["version"])
    except (KeyError, TypeError, ValueError):
        return None


def _version_time(data: Dict[str, Any]) -> Optional[datetime]:
    """When the change happened in Ingenium: `version` is the application's
    updated_at in microseconds. None (use now) when absent or implausible."""
    version = _version(data)
    if not version:
        return None
    try:
        when = datetime.fromtimestamp(version / 1_000_000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return when if datetime(2020, 1, 1, tzinfo=timezone.utc) < when <= datetime.now(timezone.utc) + timedelta(days=1) else None


def _is_stale(link: Optional[IngeniumLink], version: Optional[int]) -> bool:
    """An event older than what this link already applied. Events without a
    version (older senders) are never treated as stale."""
    return bool(link and version is not None and link.last_version is not None and version <= link.last_version)


def upsert_job(
    db: Session, org_id: int, job: Dict[str, Any], *, version: Optional[int] = None,
    update_existing: bool = True,
) -> Role:
    """Create or update the Fin AI role mirroring an Ingenium job.

    ``update_existing=False`` only creates: an action carries a snapshot of the
    job from when it was clicked, which must not overwrite a newer
    ``job.upserted`` that has already been applied.
    """
    try:
        job_id = int(job["id"])
        title = str(job["title"]).strip()[:200]
    except (KeyError, TypeError, ValueError):
        raise Rejected(422, "job.id and job.title are required")
    if not title:
        raise Rejected(422, "job.title is required")
    status = job.get("status") if job.get("status") in ("draft", "open", "closed") else "draft"

    link = get_link(db, LINK_JOB, org_id, job_id)
    role = db.get(Role, link.local_id) if link else None
    if role is not None and role.created_by is None:
        role.created_by = service_user(db).id  # see claim_linked_roles()
    if role is not None and (not update_existing or _is_stale(link, version)):
        return role
    if role is None:
        role = Role(
            id=str(uuid.uuid4()),
            title=_free_title(db, title, job_id, None),
            # Owned, so the HR Positions list shows it (it hides unowned,
            # agent-created roles) and agents only fill its blanks.
            created_by=service_user(db).id,
        )
        db.add(role)
        db.flush()
        link = set_link(db, LINK_JOB, org_id, job_id, role.id)
    elif role.title != title and not role.title.startswith(f"{title} (Ingenium #"):
        role.title = _free_title(db, title, job_id, role.id)
    role.department = job.get("department") or None
    role.location = job.get("location") or None
    role.description = job.get("description") or None
    role.jd_text = _jd_text(job) or role.jd_text
    role.status = status
    if version is not None and link is not None:
        link.last_version = version
    db.flush()
    return role


def claim_linked_roles(db: Session) -> int:
    """Give every Ingenium-synced role that still has no owner the service
    user as owner. Fin AI's Positions list hides unowned roles (it treats them
    as agent-created), so roles synced before owners were set were invisible
    there. Idempotent; returns how many were claimed."""
    roles = (
        db.query(Role)
        .filter(
            Role.created_by.is_(None),
            Role.id.in_(db.query(IngeniumLink.local_id).filter(IngeniumLink.entity_type == LINK_JOB)),
        )
        .all()
    )
    if roles:
        owner = service_user(db).id
        for role in roles:
            role.created_by = owner
        db.flush()
    return len(roles)


# ── Stage mirroring ──────────────────────────────────────────────────────

#: Ingenium's per-round board stages (pipeline spine) all read as an interview.
_INGENIUM_ROUND_STAGES = frozenset({"Technical", "Practical 1", "Practical 2", "Managerial"})


def finai_stage_for(ingenium_stage: Any) -> Optional[str]:
    stage = str(ingenium_stage or "")
    if stage in _INGENIUM_ROUND_STAGES:
        return models.STAGE_INTERVIEW
    return contract.INGENIUM_TO_FINAI_STAGE.get(stage)


def mirror_stage(db: Session, org_id: int, data: Dict[str, Any], event_id: str) -> str:
    try:
        external_id = int(data["application_id"])
    except (KeyError, TypeError, ValueError):
        raise Rejected(422, "application_id is required")
    ingenium_stage = str(data.get("stage") or "")
    on_hold = ingenium_stage == contract.INGENIUM_ON_HOLD
    target = finai_stage_for(ingenium_stage)
    if target is None and not on_hold:
        raise Rejected(422, f"Unknown Ingenium stage {data.get('stage')!r}")
    link = get_link(db, LINK_APPLICATION, org_id, external_id)
    app = db.get(Application, link.local_id) if link else None
    if app is None:
        return "ignored"  # Fin AI has never analysed this application
    version = _version(data)
    if _is_stale(link, version):
        return "stale"  # a newer Ingenium stage was already applied
    if app.stage == models.STAGE_PROCESSING:
        # The resume pipeline still owns it. Not recorded as applied: a 503
        # makes Ingenium retry with backoff until the pipeline lets go.
        raise Rejected(503, "Fin AI is still processing this application's resume")
    if version is not None:
        link.last_version = version
    previous_label = app.ingenium_stage
    app.ingenium_stage = ingenium_stage
    rs.record_milestones(app, _version_time(data), ingenium_stage=ingenium_stage)
    if on_hold or app.stage == target or contract.FINAI_TO_INGENIUM_STAGE.get(app.stage) == ingenium_stage:
        # Same Fin AI stage (e.g. Recruiter Shortlisted -> Candidate Contacted
        # are both SHORTLISTED), or a pause: only the name shown changes.
        if previous_label == ingenium_stage or rs.stage_label(app) is None:
            return "unchanged"  # e.g. an earlier name that Fin AI's finer stage already covers
        rs.record_activity(
            db, candidate_id=app.candidate_id, application_id=app.id, job_id=app.job_id,
            event_type="candidate.stage_changed",
            summary=f"Stage set to {ingenium_stage} in Ingenium",
            actor_type=rs.ACTOR_HR, actor_user_id=service_user(db).id,
            payload={"from": previous_label, "to": ingenium_stage, "source": "ingenium"},
            dedupe_key=f"ingenium:{event_id}",
        )
        return "relabelled"

    current = app.stage
    moved = db.execute(
        update(Application).where(Application.id == app.id, Application.stage == current)
        .values(stage=target).execution_options(synchronize_session="fetch")
    )
    if moved.rowcount != 1:
        raise Rejected(503, "Application changed concurrently; retry")
    app.stage = target
    rs.record_activity(
        db, candidate_id=app.candidate_id, application_id=app.id, job_id=app.job_id,
        event_type=rs._STAGE_EVENT.get(target, "candidate.stage_changed"),
        summary=f"Stage set to {ingenium_stage} in Ingenium",
        actor_type=rs.ACTOR_HR, actor_user_id=service_user(db).id,
        payload={"from": current, "to": target, "source": "ingenium"},
        dedupe_key=f"ingenium:{event_id}",
    )
    return "mirrored"


# ── Candidates (every application, analysed or not) ──────────────────────

SOURCE_INGENIUM = "ingenium"


def _clean(value: Any, limit: int = 320) -> Optional[str]:
    text = " ".join(str(value or "").split())[:limit]
    return text or None


def _apply_identity(candidate: Candidate, info: Dict[str, Any], *, overwrite: bool) -> None:
    """Ingenium is the system of record for a candidate it created here, so its
    values win. For a person Fin AI already knew (matched by email or by name
    and phone) Ingenium only fills blanks: Fin AI's resume-parsed details stay."""
    fields = {
        "name": _clean(info.get("name"), 200),
        "email": _clean(info.get("email")),
        "phone": _clean(info.get("phone"), 50),
        "location": _clean(info.get("location"), 255),
        "current_role": _clean(info.get("designation"), 255),
    }
    for column, value in fields.items():
        if value and (overwrite or not getattr(candidate, column)):
            setattr(candidate, column, value)
    candidate.email_key = rs.normalize_email(candidate.email) or candidate.email_key
    candidate.name_key = rs.normalize_name(candidate.name) or candidate.name_key
    candidate.phone_key = lookup_key("phone", rs.normalize_phone(candidate.phone)) or candidate.phone_key


def mirror_application(db: Session, org_id: int, data: Dict[str, Any], event_id: str) -> str:
    """An Ingenium application, with or without a resume. Creates the Fin AI
    candidate + application (not analysed: no AI cost) and tells Ingenium they
    are linked, so stage and interview changes follow and "Run AI analysis"
    later scores this same record. Re-sent on candidate edits to refresh it."""
    try:
        external_id = int(data["application_id"])
    except (KeyError, TypeError, ValueError):
        raise Rejected(422, "application_id is required")
    info = data.get("candidate") or {}
    if not _clean(info.get("name"), 200):
        raise Rejected(422, "candidate.name is required")

    link = get_link(db, LINK_APPLICATION, org_id, external_id)
    app = db.get(Application, link.local_id) if link else None
    if app is not None:
        candidate = db.get(Candidate, app.candidate_id)
        if candidate is not None:
            _apply_identity(candidate, info, overwrite=candidate.source == SOURCE_INGENIUM)
        return "updated"

    role = upsert_job(db, org_id, data.get("job") or {}, update_existing=False)
    email_key = rs.normalize_email(_clean(info.get("email")))
    phone_key = lookup_key("phone", rs.normalize_phone(_clean(info.get("phone"), 50)))
    name_key = rs.normalize_name(_clean(info.get("name"), 200))
    candidate = rs.find_matching_candidate(db, email_key=email_key, name_key=name_key, phone_key=phone_key)
    if candidate is None:
        candidate = Candidate(id=str(uuid.uuid4()), source=SOURCE_INGENIUM)
        _apply_identity(candidate, info, overwrite=True)
        db.add(candidate)
        db.flush()
    else:
        _apply_identity(candidate, info, overwrite=False)

    app = db.query(Application).filter(
        Application.candidate_id == candidate.id, Application.job_id == role.id
    ).first()
    if app is None:
        app = Application(
            id=str(uuid.uuid4()), candidate_id=candidate.id, job_id=role.id,
            stage=finai_stage_for(data.get("stage")) or models.STAGE_APPLIED,
            ingenium_stage=_clean(data.get("stage"), 64),
            analysis_status=rs.ANALYSIS_NOT_REQUESTED,
        )
        rs.record_milestones(app, _version_time(data), ingenium_stage=_clean(data.get("stage"), 64))
        db.add(app)
        db.flush()
        rs.record_activity(
            db, candidate_id=candidate.id, application_id=app.id, job_id=role.id,
            event_type="candidate.created", actor_type=rs.ACTOR_HR, actor_user_id=service_user(db).id,
            summary="Added from Ingenium (resume not analysed yet)",
            payload={"source": SOURCE_INGENIUM}, dedupe_key=f"ingenium:{event_id}",
        )
    link = set_link(db, LINK_APPLICATION, org_id, external_id, app.id)

    from .relay import _data, enqueue  # relay imports this module

    enqueue(db, org_id, f"finai:mirrored:{app.id}:{external_id}", contract.EVENT_APPLICATION_LINKED,
            _data(db, external_id, app, {
                "event_type": contract.EVENT_APPLICATION_LINKED,
                "summary": "Candidate added to Fin AI (resume not analysed yet)",
                "actor_type": rs.ACTOR_SYSTEM,
            }))
    return "mirrored"


# ── Round outcome (a person in Fin AI decides; Ingenium's board follows) ──

ROUND_OUTCOMES = ("not_shortlisted", "next_stage", "offer")
EVENT_ROUND_OUTCOME = "candidate.round_outcome"
_OUTCOME_LABEL = {"not_shortlisted": "Not shortlisted", "next_stage": "Next stage", "offer": "Offer"}
_FINAI_TARGET = {
    "not_shortlisted": models.STAGE_REJECTED,
    "offer": models.STAGE_OFFER,
    "next_stage": models.STAGE_INTERVIEW,
}
_FINISHED = frozenset({models.STAGE_REJECTED, models.STAGE_WITHDRAWN, models.STAGE_HIRED})


def _stage_path(current: str, target: str) -> Optional[list]:
    """Shortest chain of legal Fin AI transitions from current to target."""
    if current == target:
        return []
    queue, seen = [(current, [])], {current}
    while queue:
        stage, path = queue.pop(0)
        for nxt in sorted(rs.STAGE_TRANSITIONS.get(stage, ())):
            if nxt in seen:
                continue
            if nxt == target:
                return path + [nxt]
            seen.add(nxt)
            queue.append((nxt, path + [nxt]))
    return None


def ingenium_link_for(db: Session, application_id: str) -> Optional[IngeniumLink]:
    return db.query(IngeniumLink).filter(
        IngeniumLink.entity_type == LINK_APPLICATION, IngeniumLink.local_id == application_id
    ).first()


def record_round_outcome(db: Session, app: Application, user: User, outcome: str, note: str = "") -> Dict[str, Any]:
    """HR closes a round in Fin AI with one of three outcomes. Fin AI's own
    stage follows (via the normal stage machine, as a person) and the outcome
    is recorded as an activity, which the relay forwards to Ingenium, where it
    moves the candidate's tile on the board."""
    if outcome not in ROUND_OUTCOMES:
        raise Rejected(422, f"outcome must be one of {', '.join(ROUND_OUTCOMES)}")
    if ingenium_link_for(db, app.id) is None:
        raise Rejected(409, "This candidate is not synced with Ingenium")
    if app.stage in _FINISHED:
        raise Rejected(409, f"The candidate is already {rs._STAGE_LABEL.get(app.stage, app.stage)}")
    target = _FINAI_TARGET[outcome]
    if outcome == "next_stage" and app.stage in (models.STAGE_INTERVIEW, models.STAGE_SELECTED):
        path: list = []  # already interviewing: the next round is Ingenium's board move
    elif outcome == "offer" and app.stage == models.STAGE_OFFER:
        raise Rejected(409, "The candidate already has an offer")
    else:
        path = _stage_path(app.stage, target) or []
    for stage in path:
        rs.transition_stage(db, app, stage, actor_type=rs.ACTOR_HR, actor_user=user,
                            reason=f"Round outcome: {_OUTCOME_LABEL[outcome]}")
    who = user.name or user.email or "HR"
    summary = f"Round outcome in Fin AI: {_OUTCOME_LABEL[outcome]} (by {who})"
    if note.strip():
        summary += f" — {note.strip()[:300]}"
    rs.record_activity(
        db, candidate_id=app.candidate_id, application_id=app.id, job_id=app.job_id,
        event_type=EVENT_ROUND_OUTCOME, summary=summary, actor_type=rs.ACTOR_HR, actor_user_id=user.id,
        payload={"outcome": outcome, "by": user.email, "note": note.strip()[:300]},
        dedupe_key=f"round_outcome:{uuid.uuid4().hex}",
    )
    return {"outcome": outcome, "stage": app.stage}


# ── Read: upcoming interviews Fin AI holds for an Ingenium organization ───

def upcoming_interviews(db: Session, org_id: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Interviews created in Fin AI itself (AI screening, telephonic, panel)
    that are still ahead, for candidates synced from this organization.
    Interviews mirrored *from* Ingenium are left out: Ingenium already has them."""
    now = now or datetime.now(timezone.utc)
    mirrored = db.query(IngeniumLink.local_id).filter(IngeniumLink.entity_type == LINK_INTERVIEW)
    rows = (
        db.query(models.Interview, IngeniumLink.external_id, Candidate.name, Role.title)
        .join(IngeniumLink, (IngeniumLink.local_id == models.Interview.application_id)
              & (IngeniumLink.entity_type == LINK_APPLICATION) & (IngeniumLink.external_org_id == org_id))
        .join(Candidate, Candidate.id == models.Interview.candidate_id)
        .join(Role, Role.id == models.Interview.job_id)
        .filter(models.Interview.status == "scheduled", models.Interview.scheduled_at.isnot(None),
                models.Interview.id.notin_(mirrored))
        .order_by(models.Interview.scheduled_at)
        .all()
    )
    items = []
    for iv, external_id, name, title in rows:
        when = _as_utc(iv.scheduled_at)
        if when is None or when <= now:
            continue
        items.append({
            "id": iv.id, "scheduled_at": when.isoformat(), "mode": iv.mode,
            "candidate_name": name, "job_title": title, "ingenium_application_id": external_id,
            "duration_minutes": iv.duration_minutes,
        })
    return {"total": len(items), "interviews": items[:200]}


def run_query(db: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        org_id = int(payload.get("organization_id"))
    except (TypeError, ValueError):
        raise Rejected(422, "organization_id is required")
    if org_id not in allowed_org_ids():
        raise Rejected(404, "This Ingenium organization is not enabled here")
    if payload.get("query") == "upcoming_interviews":
        return upcoming_interviews(db, org_id)
    if payload.get("query") == "jd_questions":
        from .jd_questions import generate

        return generate(payload.get("jd") or {})
    raise Rejected(422, f"Unknown query {payload.get('query')!r}")


# ── Interviews ───────────────────────────────────────────────────────────

_INTERVIEW_STATUSES = ("scheduled", "completed", "cancelled")


def _parse_when(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns naive datetimes even for timezone=True columns; compare
    everything as aware UTC so an unchanged time never reads as a move."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def upsert_interview(db: Session, org_id: int, data: Dict[str, Any], event_id: str) -> str:
    """Mirror an interview scheduled in Ingenium onto the linked Fin AI
    application, so it shows in Fin AI's panel and timeline. Ingenium owns it:
    every field here is overwritten from Ingenium, never the other way round."""
    interview = data.get("interview") if isinstance(data.get("interview"), dict) else None
    try:
        external_app_id = int(data["application_id"])
        external_id = int((interview or {})["id"])
    except (KeyError, TypeError, ValueError):
        raise Rejected(422, "application_id and interview.id are required")
    app_link = get_link(db, LINK_APPLICATION, org_id, external_app_id)
    app = db.get(Application, app_link.local_id) if app_link else None
    if app is None:
        return "ignored"  # Fin AI has never analysed this application

    version = _version(data)
    link = get_link(db, LINK_INTERVIEW, org_id, external_id)
    if _is_stale(link, version):
        return "stale"
    status = interview.get("status") if interview.get("status") in _INTERVIEW_STATUSES else "scheduled"
    when = _parse_when(interview.get("scheduled_at"))
    interviewer = str(interview.get("interviewer") or "").strip()
    detail = " · ".join(str(v) for v in (interview.get("interview_type"), interview.get("mode")) if v)

    row = db.get(models.Interview, link.local_id) if link else None
    created = row is None
    if created:
        row = models.Interview(
            id=str(uuid.uuid4()), application_id=app.id, candidate_id=app.candidate_id,
            job_id=app.job_id, mode="human",
        )
        db.add(row)
    previous = (row.status, row.scheduled_at)
    row.scheduled_at = when
    # interviews.interviewer_email scopes what an interviewer-role user can
    # see, so only an actual address goes there; a bare name stays in detail.
    row.interviewer_email = interviewer.lower() if "@" in interviewer else None
    row.status = status
    row.status_detail = f"Scheduled in Ingenium: {detail}" + (
        f" with {interviewer}" if interviewer and "@" not in interviewer else ""
    )
    row.completed_at = (row.completed_at or datetime.now(timezone.utc)) if status == "completed" else None
    db.flush()
    link = set_link(db, LINK_INTERVIEW, org_id, external_id, row.id) if created else link
    if version is not None:
        link.last_version = version

    when_text = when.strftime("%d %b %Y %H:%M UTC") if when else "an unspecified time"
    if created:
        event_type, summary = "candidate.interview_scheduled", f"Interview scheduled in Ingenium for {when_text}"
    elif status != previous[0]:
        event_type, summary = f"candidate.interview_{status}", f"Interview {status} in Ingenium"
    elif _as_utc(when) != _as_utc(previous[1]):
        event_type, summary = "candidate.interview_rescheduled", f"Interview moved in Ingenium to {when_text}"
    else:
        return "updated"  # e.g. a new interviewer: saved, but nothing for the timeline
    rs.record_activity(
        db, candidate_id=app.candidate_id, application_id=app.id, job_id=app.job_id,
        event_type=event_type, summary=summary, actor_type=rs.ACTOR_HR,
        actor_user_id=service_user(db).id,
        payload={"interview_id": row.id, "source": "ingenium", "ingenium_interview_id": external_id},
        dedupe_key=f"ingenium:{event_id}",
    )
    return "created" if created else "updated"


# ── Actions ──────────────────────────────────────────────────────────────

def _analyze(db: Session, org_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    from ...api.recruitment import RESUME_DIR, _dispatch, _looks_like_pdf

    external_id = int(data["application_id"])
    linked = get_link(db, LINK_APPLICATION, org_id, external_id)
    mirrored = db.get(Application, linked.local_id) if linked else None
    if linked is not None and not (mirrored is not None and mirrored.analysis_status == rs.ANALYSIS_NOT_REQUESTED):
        raise Rejected(409, "Fin AI has already analysed this application")
    pending = get_link(db, LINK_UPLOAD, org_id, external_id)
    if pending is not None:
        in_flight = db.get(ResumeUpload, pending.local_id)
        if in_flight is not None and in_flight.status in ("queued", "processing"):
            raise Rejected(409, "Fin AI is already analysing this application's resume")
    role = upsert_job(db, org_id, data.get("job") or {}, update_existing=False)
    if mirrored is not None:
        role = db.get(Role, mirrored.job_id) or role  # score the record that already exists
    if role.status == "closed":
        raise Rejected(409, "This job is closed in Ingenium, so Fin AI will not analyse resumes for it")

    resume = data.get("resume") or {}
    try:
        content = base64.b64decode(str(resume.get("data_b64") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise Rejected(422, "resume.data_b64 is not valid base64")
    if not content:
        raise Rejected(422, "The resume is empty")
    if len(content) > MAX_UPLOAD_BYTES:
        raise Rejected(413, f"The resume exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit")
    if not _looks_like_pdf(content):
        raise Rejected(422, "Fin AI accepts PDF resumes only")

    name = safe_filename(str(resume.get("filename") or "resume.pdf"))
    if not name.lower().endswith(".pdf"):
        name = f"{name}.pdf"
    upload_id = str(uuid.uuid4())
    os.makedirs(RESUME_DIR, exist_ok=True)
    stored = os.path.join(RESUME_DIR, f"{upload_id}_{name}")
    with open(stored, "wb") as out:
        out.write(content)

    user = service_user(db)
    batch = ResumeBatch(id=str(uuid.uuid4()), job_id=role.id, uploaded_by=user.id, total_files=1)
    db.add(batch)
    db.flush()
    upload = ResumeUpload(
        id=upload_id, batch_id=batch.id, job_id=role.id, original_filename=name,
        stored_path=stored, status="queued",
        # Pin the resume to the mirrored person, so analysis scores that record
        # even if the resume's email differs from what Ingenium holds.
        candidate_id=mirrored.candidate_id if mirrored is not None else None,
    )
    db.add(upload)
    set_link(db, LINK_UPLOAD, org_id, external_id, upload.id)
    db.commit()
    _dispatch(db, upload)  # Celery if up, else the same in-process fallback the panel uses
    return {"upload_id": upload.id, "job_id": role.id}


def _linked_application(db: Session, org_id: int, data: Dict[str, Any]) -> Application:
    external_id = int(data["application_id"])
    link = get_link(db, LINK_APPLICATION, org_id, external_id)
    app = db.get(Application, link.local_id) if link else None
    if app is None:
        raise Rejected(409, "Fin AI has no record of this application yet; run the analysis first")
    return app


def _call_panel_route(fn, *args, **kwargs) -> Dict[str, Any]:
    """Run one of the recruitment panel's own handlers, turning its HTTP
    errors into a Rejected with the same status and message."""
    try:
        return fn(*args, **kwargs)
    except HTTPException as exc:
        raise Rejected(exc.status_code, str(exc.detail))


def run_action(db: Session, org_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    from ...api.recruitment import ScreeningInviteIn, send_screening_invite, trigger_fraud_scan

    action = data.get("action")
    try:
        int(data["application_id"])
    except (KeyError, TypeError, ValueError):
        raise Rejected(422, "application_id is required")
    if action == contract.ACTION_ANALYZE:
        return _analyze(db, org_id, data)
    if action == contract.ACTION_FRAUD_SCAN:
        app = _linked_application(db, org_id, data)
        result = _call_panel_route(trigger_fraud_scan, app.id, db=db, user=service_user(db))
        return {"fraud_scan_id": result.get("id"), "status": result.get("status")}
    if action == contract.ACTION_SCREENING_INVITE:
        app = _linked_application(db, org_id, data)
        result = _call_panel_route(
            send_screening_invite, app.id, body=ScreeningInviteIn(), db=db, user=service_user(db)
        )
        return {"session_id": result.get("session_id"), "email_sent": result.get("email_sent")}
    raise Rejected(422, f"Unknown action {action!r}")


# ── Entry point ──────────────────────────────────────────────────────────

def already_applied(db: Session, event_id: str) -> bool:
    return db.get(IngeniumInboundEvent, event_id) is not None


def apply_event(db: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Apply one event. Returns {"status": ...}. Raises Rejected.

    Idempotent by event id. State events record the id in the same commit as
    their effect. Actions record it *before* running, so a crash mid-action
    can at worst drop that action — never email a candidate twice — and drop
    the record again if the action fails, so a retry can still go through.
    """
    event_id = str(payload.get("event_id") or "")
    event_type = str(payload.get("event_type") or "")
    data = payload.get("data")
    if not event_id or not event_type or not isinstance(data, dict):
        raise Rejected(422, "event_id, event_type and data are required")
    try:
        org_id = int(payload.get("organization_id"))
    except (TypeError, ValueError):
        raise Rejected(422, "organization_id is required")
    if org_id not in allowed_org_ids():
        raise Rejected(404, "This Ingenium organization is not enabled here")
    if already_applied(db, event_id):
        return {"status": "duplicate"}

    if event_type == contract.EVENT_ACTION_REQUESTED:
        db.add(IngeniumInboundEvent(event_id=event_id, event_type=event_type))
        try:
            db.commit()
        except IntegrityError:  # a concurrent delivery of the same event got there first
            db.rollback()
            return {"status": "duplicate"}
        try:
            result = run_action(db, org_id, data)
        except BaseException:
            db.rollback()
            marker = db.get(IngeniumInboundEvent, event_id)
            if marker is not None:
                db.delete(marker)
                db.commit()
            raise
        db.commit()
        return {"status": "ok", **result}

    rematch_role: Optional[str] = None
    requirement_before = ""
    if event_type == contract.EVENT_JOB_UPSERTED:
        job_link = _job_link(db, org_id, data.get("job") or {})
        existing_role = db.get(Role, job_link.local_id) if job_link else None
        requirement_before = rs.build_requirement_text(existing_role) if existing_role else ""
        role = upsert_job(db, org_id, data.get("job") or {}, version=_version(data))
        rematch_role = role.id
        outcome: Dict[str, Any] = {"status": "ok", "job_id": role.id}
    elif event_type == contract.EVENT_APPLICATION_STAGE:
        outcome = {"status": mirror_stage(db, org_id, data, event_id)}
    elif event_type == contract.EVENT_INTERVIEW_UPSERTED:
        outcome = {"status": upsert_interview(db, org_id, data, event_id)}
    elif event_type == contract.EVENT_APPLICATION_UPSERTED:
        outcome = {"status": mirror_application(db, org_id, data, event_id)}
    else:
        raise Rejected(422, f"Unknown event type {event_type!r}")
    db.add(IngeniumInboundEvent(event_id=event_id, event_type=event_type))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"status": "duplicate"}
    if rematch_role is not None:
        # A job that just got (or changed) its description: match the resumes
        # that were analysed without one. Best effort; the event is applied.
        from ...api.recruitment import rematch_job_if_described
        try:
            outcome["rematched"] = rematch_job_if_described(db, rematch_role, requirement_before)
        except Exception:
            db.rollback()
            logger.warning("[ingenium] re-match after job update failed for role %s", rematch_role, exc_info=True)
    return outcome


def _job_link(db: Session, org_id: int, job: Dict[str, Any]):
    try:
        return get_link(db, LINK_JOB, org_id, int(job["id"]))
    except (KeyError, TypeError, ValueError):
        return None  # upsert_job rejects it with a proper message
