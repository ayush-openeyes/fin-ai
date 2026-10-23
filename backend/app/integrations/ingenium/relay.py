"""Tell Ingenium what Fin AI found — the relay thread.

Read-only over the recruitment tables. It never hooks into the code paths
that produce results; it follows the trail they already leave:

* a ``resume_uploads`` row Ingenium asked for reaching ``parsed``/``duplicate``
  -> ``application.linked`` (with the scores), or ``failed`` ->
  ``analysis.failed``;
* every new ``candidate_activities`` row on a linked application — that
  table is already "the timeline AND the audit trail", one row per AI result
  or HR action — is forwarded as-is with a snapshot of the application;
* a linked screening session reaching ``completed`` (which writes no activity
  row of its own) -> ``candidate.screening_completed``.

Each becomes one ``ingenium_outbox`` row with a deterministic event id, then
is delivered signed, with retries and backoff. Rows are claimed by
compare-and-set (portable to SQLite), so even two relays never double-send.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from sqlalchemy import and_, or_, true, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...config import settings
from ...models import (
    Application,
    CandidateActivity,
    FraudScan,
    ResumeUpload,
    ScreenCheck,
    ScreeningResult,
    ScreeningSession,
)
from ...services import screen_monitor
from ...services import recruitment_service as rs
from . import contract
from .models import (
    LINK_APPLICATION,
    LINK_UPLOAD,
    OUTBOX_DEAD,
    OUTBOX_PENDING,
    OUTBOX_SENDING,
    OUTBOX_SENT,
    IngeniumLink,
    IngeniumOutbox,
    IngeniumSyncState,
)
from .service import claim_linked_roles, events_url_allowed, is_active

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 3
BATCH = 200
SEND_BATCH = 20
LEASE_SECONDS = 120
MAX_ATTEMPTS = 8
REQUEST_TIMEOUT = 8
PERMANENT_STATUSES = frozenset({400, 404, 409, 410, 413, 422})
CURSOR_ACTIVITY = "activity"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite hands back naive datetimes even for timezone=True columns."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ── Snapshot ─────────────────────────────────────────────────────────────

def snapshot(db: Session, app: Application) -> Dict[str, Any]:
    fraud = None
    if app.fraud_scan_id:
        scan = db.get(FraudScan, app.fraud_scan_id)
        if scan is not None:
            result = scan.result if isinstance(scan.result, dict) else {}
            fraud = {"status": scan.status, "risk_score": result.get("risk_score"), "verdict": result.get("verdict")}
    screening = None
    if app.screening_session_id:
        session = db.get(ScreeningSession, app.screening_session_id)
        if session is not None:
            latest = (
                db.query(ScreeningResult).filter(ScreeningResult.session_id == session.id)
                .order_by(ScreeningResult.created_at.desc()).first()
            )
            screening = {
                "status": session.status,
                "verdict": latest.verdict if latest else None,
                "score": latest.jd_match_score if latest else None,
                # AI screen checks while the candidate shared their screen;
                # None when no screen was shared.
                "screen_integrity": screen_monitor.brief(db, session.id),
            }
    return {
        "stage": app.stage,
        "analysis_status": app.analysis_status,
        # score_view fails closed: a value without "computed" provenance is
        # sent with its real status, and Ingenium's UI labels it accordingly.
        "scores": {k: rs.score_view(app, k) for k in ("ats_score", "match_score", "skill_match_score")},
        "matched_skills": list(app.matched_skills or []),
        "missing_skills": list(app.missing_skills or []),
        "recommendation": app.recommendation,
        "ai_summary": app.ai_summary,
        "fraud": fraud,
        "screening": screening,
    }


def finai_url(app: Application) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/recruitment/jobs/{app.job_id}/candidates/{app.id}"


def _data(db: Session, link_external_id: int, app: Application, activity: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ingenium_application_id": link_external_id,
        "finai_application_id": app.id,
        "activity": activity,
        "snapshot": snapshot(db, app),
        "finai_url": finai_url(app),
    }


# ── Outbox ───────────────────────────────────────────────────────────────

def enqueue(db: Session, org_id: int, event_id: str, event_type: str, data: Dict[str, Any]) -> bool:
    if db.query(IngeniumOutbox.id).filter(IngeniumOutbox.event_id == event_id).first():
        return False
    db.add(IngeniumOutbox(
        external_org_id=org_id,
        event_id=event_id,
        event_type=event_type,
        payload={
            "contract": contract.CONTRACT_VERSION,
            "event_id": event_id,
            "event_type": event_type,
            "organization_id": org_id,
            "occurred_at": _now().isoformat(),
            "data": data,
        },
        status=OUTBOX_PENDING,
        attempts=0,
        last_error="",
    ))
    try:
        db.flush()
    except IntegrityError:  # another relay queued it first
        db.rollback()
        return False
    return True


# ── Detection ────────────────────────────────────────────────────────────

def resolve_uploads(db: Session) -> int:
    """Turn finished analyses Ingenium asked for into application links."""
    queued = 0
    for link in db.query(IngeniumLink).filter(IngeniumLink.entity_type == LINK_UPLOAD).all():
        upload = db.get(ResumeUpload, link.local_id)
        if upload is None:
            continue
        if upload.status in ("parsed", "duplicate") and upload.application_id:
            app = db.get(Application, upload.application_id)
            if app is None:
                continue
            existing = db.query(IngeniumLink).filter(
                IngeniumLink.entity_type == LINK_APPLICATION,
                IngeniumLink.external_org_id == link.external_org_id,
                IngeniumLink.external_id == link.external_id,
            ).first()
            if existing is None:
                db.add(IngeniumLink(
                    entity_type=LINK_APPLICATION, external_org_id=link.external_org_id,
                    external_id=link.external_id, local_id=app.id,
                ))
            summary = (
                "Fin AI analysed the resume" if upload.status == "parsed"
                else "Fin AI already had this candidate for this job; linked to the existing record"
            )
            if enqueue(db, link.external_org_id, f"finai:linked:{upload.id}", contract.EVENT_APPLICATION_LINKED,
                       _data(db, link.external_id, app, {"event_type": contract.EVENT_APPLICATION_LINKED,
                                                         "summary": summary, "actor_type": rs.ACTOR_AI})):
                queued += 1
            db.delete(link)
        elif upload.status == "failed":
            event_id = f"finai:upload_failed:{upload.id}:{upload.attempts or 0}"
            data = {
                "ingenium_application_id": link.external_id,
                "finai_application_id": "",
                "activity": {"event_type": contract.EVENT_ANALYSIS_FAILED,
                             "summary": f"Fin AI could not analyse the resume: {upload.error or 'unknown error'}",
                             "actor_type": rs.ACTOR_SYSTEM},
                "error": upload.error or "",
            }
            if enqueue(db, link.external_org_id, event_id, contract.EVENT_ANALYSIS_FAILED, data):
                queued += 1
    db.commit()
    return queued


def _cursor(db: Session) -> IngeniumSyncState:
    state = db.get(IngeniumSyncState, CURSOR_ACTIVITY)
    if state is None:
        # First run starts from now: history from before the bridge existed is
        # not news to Ingenium, and a linked event already carries the scores.
        state = IngeniumSyncState(key=CURSOR_ACTIVITY, cursor_ts=_now(), cursor_id="")
        db.add(state)
        db.flush()
    return state


def forward_activity(db: Session) -> int:
    state = _cursor(db)
    cutoff = _now() - timedelta(seconds=SETTLE_SECONDS)
    cursor_ts = _aware(state.cursor_ts)
    rows = (
        db.query(CandidateActivity, IngeniumLink)
        .join(IngeniumLink, and_(
            IngeniumLink.entity_type == LINK_APPLICATION,
            IngeniumLink.local_id == CandidateActivity.application_id,
        ))
        .filter(
            CandidateActivity.created_at <= cutoff,
            tuple_(CandidateActivity.created_at, CandidateActivity.id) > tuple_(cursor_ts, state.cursor_id)
            if cursor_ts is not None else true(),
        )
        .order_by(CandidateActivity.created_at, CandidateActivity.id)
        .limit(BATCH)
        .all()
    )
    queued = 0
    for activity, link in rows:
        state.cursor_ts, state.cursor_id = activity.created_at, activity.id
        if (activity.payload or {}).get("source") == "ingenium":
            continue  # our own mirror of an Ingenium stage change; don't echo it back
        app = db.get(Application, activity.application_id)
        if app is None:
            continue
        forwarded = {
            "event_type": activity.event_type, "summary": activity.summary, "actor_type": activity.actor_type,
        }
        if activity.event_type == "candidate.round_outcome":
            forwarded["outcome"] = (activity.payload or {}).get("outcome")
            forwarded["by"] = (activity.payload or {}).get("by")
        data = _data(db, link.external_id, app, forwarded)
        if enqueue(db, link.external_org_id, f"finai:activity:{activity.id}", activity.event_type, data):
            queued += 1
    db.commit()
    return queued


def detect_screening_completions(db: Session) -> int:
    queued = 0
    rows = (
        db.query(Application, IngeniumLink, ScreeningSession)
        .join(IngeniumLink, and_(
            IngeniumLink.entity_type == LINK_APPLICATION, IngeniumLink.local_id == Application.id,
        ))
        .join(ScreeningSession, ScreeningSession.id == Application.screening_session_id)
        .filter(ScreeningSession.status == "completed")
        .all()
    )
    for app, link, session in rows:
        event_id = f"finai:screening_completed:{session.id}"
        if enqueue(db, link.external_org_id, event_id, "candidate.screening_completed", _data(
            db, link.external_id, app,
            {"event_type": "candidate.screening_completed", "summary": "AI screening interview completed",
             "actor_type": rs.ACTOR_AI},
        )):
            queued += 1
    db.commit()
    return queued


def detect_integrity_flags(db: Session) -> int:
    """One event per linked interview, the first time an AI screen check
    flags possible cheating, so Ingenium hears about it while the interview
    is still running (the completion event later carries the final counts)."""
    queued = 0
    rows = (
        db.query(Application, IngeniumLink, ScreeningSession)
        .join(IngeniumLink, and_(
            IngeniumLink.entity_type == LINK_APPLICATION, IngeniumLink.local_id == Application.id,
        ))
        .join(ScreeningSession, ScreeningSession.id == Application.screening_session_id)
        .filter(
            db.query(ScreenCheck.id)
            .filter(ScreenCheck.session_id == ScreeningSession.id, ScreenCheck.status == screen_monitor.STATUS_FLAGGED)
            .exists()
        )
        .all()
    )
    for app, link, session in rows:
        event_id = f"finai:screen_flagged:{session.id}"
        first = (
            db.query(ScreenCheck)
            .filter(ScreenCheck.session_id == session.id, ScreenCheck.status == screen_monitor.STATUS_FLAGGED)
            .order_by(ScreenCheck.captured_at.asc())
            .first()
        )
        label = screen_monitor.CATEGORIES.get(first.category or "other", "Possible cheating") if first else "Possible cheating"
        summary = f"AI screen check flagged possible cheating: {label}"
        if first and first.reason:
            summary += f" — {first.reason}"
        if enqueue(db, link.external_org_id, event_id, "candidate.integrity_flagged", _data(
            db, link.external_id, app,
            {"event_type": "candidate.integrity_flagged", "summary": summary[:500], "actor_type": rs.ACTOR_AI},
        )):
            queued += 1
    db.commit()
    return queued


# ── Delivery ─────────────────────────────────────────────────────────────

def _due(now: datetime):
    return or_(
        and_(IngeniumOutbox.status == OUTBOX_PENDING, IngeniumOutbox.next_attempt_at <= now),
        and_(IngeniumOutbox.status == OUTBOX_SENDING, IngeniumOutbox.locked_until < now),
    )


def backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(15 * (2 ** max(attempts - 1, 0)), 3600))


def claim(db: Session, now: datetime) -> List[int]:
    ids = [r[0] for r in db.query(IngeniumOutbox.id).filter(_due(now)).order_by(IngeniumOutbox.id).limit(SEND_BATCH)]
    claimed = []
    for row_id in ids:
        moved = db.execute(
            update(IngeniumOutbox).where(IngeniumOutbox.id == row_id, _due(now))
            .values(status=OUTBOX_SENDING, locked_until=now + timedelta(seconds=LEASE_SECONDS))
            .execution_options(synchronize_session=False)
        )
        if moved.rowcount == 1:
            claimed.append(row_id)
    db.commit()
    return claimed


def send(http: requests.Session, event_id: str, body: bytes) -> tuple:
    """Returns (ok, permanent, error)."""
    headers = contract.signed_headers(settings.INGENIUM_INTEGRATION_SECRET, contract.TO_INGENIUM, body, event_id)
    try:
        # allow_redirects=False: requests follows redirects by default, which
        # would re-send this signed body to wherever a 3xx points.
        response = http.post(
            settings.INGENIUM_EVENTS_URL, data=body, headers=headers, timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        return False, False, f"{type(exc).__name__}: {exc}"[:500]
    if 200 <= response.status_code < 300:
        if contract.is_ack(response.text):
            return True, False, ""
        return False, False, (
            f"HTTP {response.status_code} but not a bridge acknowledgement "
            f"(wrong INGENIUM_EVENTS_URL?): {response.text[:200]}"
        )
    return False, response.status_code in PERMANENT_STATUSES, f"HTTP {response.status_code}: {response.text[:400]}"


def dispatch_once(session_factory, http: requests.Session) -> int:
    if not settings.INGENIUM_EVENTS_URL:
        return 0
    if not events_url_allowed():
        # Leave everything queued so nothing is lost; it drains once fixed.
        logger.warning(
            "[ingenium] not sending: INGENIUM_EVENTS_URL is plain http to a non-loopback host; "
            "use https or set INGENIUM_ALLOW_PLAIN_HTTP (see docs/integration/ingenium.md)"
        )
        return 0
    db = session_factory()
    try:
        claimed = claim(db, _now())
        delivered = 0
        for row_id in claimed:
            row = db.get(IngeniumOutbox, row_id)
            if row is None or row.status != OUTBOX_SENDING:
                continue
            body = json.dumps(row.payload, separators=(",", ":"), default=str).encode("utf-8")
            event_id = row.event_id
            db.commit()  # no transaction open across the network call
            ok, permanent, error = send(http, event_id, body)
            row = db.get(IngeniumOutbox, row_id)
            row.attempts = (row.attempts or 0) + 1
            row.locked_until = None
            if ok:
                row.status, row.sent_at, row.last_error = OUTBOX_SENT, _now(), ""
                delivered += 1
            elif permanent or row.attempts >= MAX_ATTEMPTS:
                row.status, row.last_error = OUTBOX_DEAD, error
                logger.warning("[ingenium] event %s dead after %s attempt(s): %s", event_id, row.attempts, error)
            else:
                row.status, row.last_error = OUTBOX_PENDING, error
                row.next_attempt_at = _now() + backoff(row.attempts)
            db.commit()
        return delivered
    finally:
        db.close()


# ── Loop ─────────────────────────────────────────────────────────────────

def tick(session_factory, http: requests.Session) -> None:
    for step in (resolve_uploads, forward_activity, detect_screening_completions, detect_integrity_flags):
        db = session_factory()
        try:
            step(db)
        except Exception:  # one failing step must not starve the others
            db.rollback()
            logger.warning("[ingenium] relay step %s failed", step.__name__, exc_info=True)
        finally:
            db.close()
    try:
        dispatch_once(session_factory, http)
    except Exception:
        logger.warning("[ingenium] relay dispatch failed", exc_info=True)


class Relay:
    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _run(self) -> None:
        http = requests.Session()
        interval = max(settings.INGENIUM_SYNC_INTERVAL_SECONDS, 5)
        while not self._stop.is_set():
            tick(self._session_factory, http)
            self._stop.wait(interval)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="ingenium-relay", daemon=True)
        self._thread.start()
        logger.info("[ingenium] relay started")

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)


def start_relay(session_factory) -> Optional[Relay]:
    if not is_active():
        if settings.INGENIUM_INTEGRATION_ENABLED:
            logger.warning(
                "[ingenium] relay not started: INGENIUM_INTEGRATION_SECRET unset or shorter than "
                "32 chars, or INGENIUM_ORG_IDS unset"
            )
        return None
    try:
        db = session_factory()
        try:
            claimed = claim_linked_roles(db)
            db.commit()
        finally:
            db.close()
        if claimed:
            logger.info("[ingenium] gave %d synced role(s) an owner so Positions shows them", claimed)
    except Exception as exc:  # never block the relay on this housekeeping
        logger.warning("[ingenium] could not claim synced roles: %s", exc)
    relay = Relay(session_factory)
    relay.start()
    return relay
