"""Fin AI's HTTP surface for the Ingenium bridge (docs/integration/ingenium.md).

No user session on these routes, by design: Ingenium is a server, not a
signed-in person, and the HMAC signature (integrations/ingenium/contract.py)
is the authentication. That is also why this router is mounted without
main.py's blanket get_current_user guard — and why it must never fall back to
deps.py's development-mode user: a bad signature is a 401 in every
environment. While the bridge is not fully configured every route answers 404,
exactly as if this router did not exist.
"""
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..integrations.ingenium import contract
from ..integrations.ingenium.service import Rejected, apply_event, is_active, run_query

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/integrations/ingenium", tags=["integrations"])

MAX_BODY_BYTES = 30 * 1024 * 1024  # a base64 PDF at the upload limit, plus envelope


@router.post("/events", include_in_schema=False)
async def receive_event(request: Request, db: Session = Depends(get_db)):
    if not is_active():
        raise HTTPException(status_code=404, detail="Not Found")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    if not contract.verify(
        settings.INGENIUM_INTEGRATION_SECRET,
        contract.TO_FINAI,
        request.headers.get(contract.TIMESTAMP_HEADER),
        request.headers.get(contract.SIGNATURE_HEADER),
        body,
    ):
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    try:
        return apply_event(db, payload)
    except Rejected as exc:
        logger.info("[ingenium] event %s rejected (%s): %s", payload.get("event_id"), exc.status_code, exc.message)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post("/query", include_in_schema=False)
async def receive_query(request: Request, db: Session = Depends(get_db)):
    """Signed read-only questions from Ingenium (e.g. upcoming interviews).
    Same authentication as /events; nothing here writes."""
    if not is_active():
        raise HTTPException(status_code=404, detail="Not Found")
    body = await request.body()
    if len(body) > 64 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large")
    if not contract.verify(
        settings.INGENIUM_INTEGRATION_SECRET,
        contract.TO_FINAI,
        request.headers.get(contract.TIMESTAMP_HEADER),
        request.headers.get(contract.SIGNATURE_HEADER),
        body,
    ):
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    try:
        return run_query(db, payload)
    except Rejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


@router.get("/status", include_in_schema=False)
def status():
    """Liveness for the bridge only; reveals nothing beyond on/off."""
    if not is_active():
        raise HTTPException(status_code=404, detail="Not Found")
    return {"enabled": True, "contract": contract.CONTRACT_VERSION}
