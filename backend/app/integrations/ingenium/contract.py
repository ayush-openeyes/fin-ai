"""The Ingenium <-> Fin AI wire contract: request signing and stage vocabulary.

This file is mirrored, verbatim apart from this paragraph, in Ingenium at
``apps/api/app/services/finai/contract.py``. The two products are
separate repositories with separate deploys, so nothing can import across
them; keeping one hand-synced copy on each side is the same tradeoff
Ingenium's ``services/handoff_ticket.py`` already makes with the admin console. Both
copies carry the same ``CONTRACT_VERSION``; bump it on both sides together.

Signing: every request carries
``X-Integration-Timestamp`` (unix seconds) and
``X-Integration-Signature: v1=<hex HMAC-SHA256>`` over
``"<direction>.<timestamp>.<raw body>"``. The direction is part of the signed
string so a request captured going one way can never be replayed back the
other way, even though both directions share one secret. Requests older or
newer than ``MAX_SKEW_SECONDS`` are refused; replays inside that window are
absorbed by the receiver's event-id idempotency.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

CONTRACT_VERSION = "1"

SIGNATURE_HEADER = "X-Integration-Signature"
TIMESTAMP_HEADER = "X-Integration-Timestamp"
EVENT_ID_HEADER = "X-Integration-Event-Id"
CONTRACT_HEADER = "X-Integration-Contract"

TO_FINAI = "ingenium->finai"
TO_INGENIUM = "finai->ingenium"

MAX_SKEW_SECONDS = 300

# ── Event types ──────────────────────────────────────────────────────────
# Ingenium -> Fin AI
EVENT_JOB_UPSERTED = "job.upserted"
EVENT_APPLICATION_STAGE = "application.stage_changed"
EVENT_ACTION_REQUESTED = "action.requested"
EVENT_INTERVIEW_UPSERTED = "interview.upserted"
EVENT_APPLICATION_UPSERTED = "application.upserted"  # every candidate, analysed or not
# Fin AI -> Ingenium (plus every forwarded ``candidate.*`` activity type)
EVENT_APPLICATION_LINKED = "application.linked"
EVENT_ANALYSIS_FAILED = "analysis.failed"

ACTION_ANALYZE = "analyze"
ACTION_FRAUD_SCAN = "fraud_scan"
ACTION_SCREENING_INVITE = "screening_invite"
ACTIONS = (ACTION_ANALYZE, ACTION_FRAUD_SCAN, ACTION_SCREENING_INVITE)

# ── Stage vocabulary ─────────────────────────────────────────────────────
# Ingenium owns the stage. Fin AI mirrors it with the closest stage it has;
# Fin AI's finer-grained stages fold back onto Ingenium's for display only.
INGENIUM_TO_FINAI_STAGE: dict[str, str] = {
    # The recruitment stages (2026-10-26 process), in order.
    "Resume Received": "APPLIED",
    "Initial Screening": "SCREENING",
    "Recruiter Shortlisted": "SHORTLISTED",
    "Candidate Contacted": "SHORTLISTED",
    "Profile Shared with Hiring Manager": "SHORTLISTED",
    "Hiring Manager Shortlisted": "SHORTLISTED",
    "First Technical Interview": "INTERVIEW",
    "Practical Assessment": "INTERVIEW",
    "Managerial / Final Interview": "INTERVIEW",
    "HR Discussion": "INTERVIEW",
    "Documentation & Reference Check": "INTERVIEW",
    "Offer Released": "OFFER",
    "Offer Accepted": "OFFER",
    "Notice Period / Joining Follow-up": "OFFER",
    "Joined": "HIRED",
    "Withdrawn by Candidate": "WITHDRAWN",
    # Earlier names, still sent for history and by older builds.
    "Applied": "APPLIED",
    "Screening": "SCREENING",
    "Interview": "INTERVIEW",
    "Offer": "OFFER",
    "Hired": "HIRED",
    "Rejected": "REJECTED",
    "Withdrawn": "WITHDRAWN",
}

#: A pause, not a position: the candidate keeps the Fin AI stage they had and
#: only the stage name shown changes.
INGENIUM_ON_HOLD = "On Hold"

FINAI_TO_INGENIUM_STAGE: dict[str, str] = {
    "PROCESSING": "Applied",
    "APPLIED": "Applied",
    "SCREENING": "Screening",
    "SHORTLISTED": "Screening",
    "INTERVIEW": "Interview",
    "SELECTED": "Offer",
    "OFFER": "Offer",
    "HIRED": "Hired",
    "REJECTED": "Rejected",
    "WITHDRAWN": "Withdrawn",
}


def sign(secret: str, direction: str, timestamp: int, body: bytes) -> str:
    message = f"{direction}.{timestamp}.".encode() + body
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def signed_headers(secret: str, direction: str, body: bytes, event_id: str) -> dict[str, str]:
    timestamp = int(time.time())
    return {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: str(timestamp),
        SIGNATURE_HEADER: sign(secret, direction, timestamp, body),
        EVENT_ID_HEADER: event_id,
        CONTRACT_HEADER: CONTRACT_VERSION,
    }


def verify(
    secret: str,
    direction: str,
    timestamp_header: str | None,
    signature_header: str | None,
    body: bytes,
    *,
    now: float | None = None,
) -> bool:
    """True only for a correctly signed, fresh request. Never raises."""
    if not secret or not timestamp_header or not signature_header:
        return False
    try:
        timestamp = int(timestamp_header)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - timestamp) > MAX_SKEW_SECONDS:
        return False
    expected = sign(secret, direction, timestamp, body)
    return hmac.compare_digest(expected, signature_header.strip())


def is_ack(body: str) -> bool:
    """Whether a 2xx response body is the bridge's own acknowledgement.

    A status code alone is not proof of delivery: a misrouted URL can land on
    some other app's catch-all page and answer 200 with HTML. Only a JSON
    object carrying a string ``status`` — what both receivers return — counts.
    """
    try:
        parsed = json.loads(body)
    except ValueError:
        return False
    return isinstance(parsed, dict) and isinstance(parsed.get("status"), str)
