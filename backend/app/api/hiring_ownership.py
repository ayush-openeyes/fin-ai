"""Which hiring features Fin AI still offers, now that Ingenium owns hiring.

Ingenium is the system of record for jobs, candidates, stages, offers and
panel interviews (docs/integration/ingenium.md). Fin AI keeps the AI work:
resume scoring, fraud checks, AI and telephonic screening.

While HIRING_EDITS_IN_FINAI is False, the panel endpoints that create, edit or
move hiring data answer 410 Gone, and each refusal is logged with the
"[ats-retired]" marker so the calls that still arrive can be counted before
the code is removed. The Ingenium bridge never goes through these endpoints
(it calls recruitment_service directly), so the sync is unaffected.

It is one switch on purpose: setting it back to True restores the previous
behaviour unchanged. The frontend has the same switch in
recruitment/_components/ownership.ts.
"""
import logging
from typing import Iterable, Set

from fastapi import HTTPException
from sqlalchemy.orm import Session

from ..integrations.ingenium.models import LINK_JOB, IngeniumLink

logger = logging.getLogger(__name__)

HIRING_EDITS_IN_FINAI = False

#: Workflow templates that only move stages, hidden while edits are off.
STAGE_ONLY_WORKFLOWS = frozenset({"auto_shortlist"})


def refuse_if_retired(what: str, user_email: str = "") -> None:
    """Raise 410 for a retired hiring action; a no-op while edits are on."""
    if HIRING_EDITS_IN_FINAI:
        return
    logger.warning("[ats-retired] refused %s for %s", what, user_email or "unknown user")
    raise HTTPException(
        status_code=410,
        detail=f"{what} is managed in Ingenium now. Fin AI shows hiring data read-only.",
    )


def synced_job_ids(db: Session, job_ids: Iterable[str]) -> Set[str]:
    """The subset of these Fin AI job (role) ids that mirror an Ingenium job."""
    ids = list(job_ids)
    if not ids:
        return set()
    rows = (
        db.query(IngeniumLink.local_id)
        .filter(IngeniumLink.entity_type == LINK_JOB, IngeniumLink.local_id.in_(ids))
        .all()
    )
    return {r[0] for r in rows}
