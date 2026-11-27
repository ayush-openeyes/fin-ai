import os
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.orm import Session

from .. import models
from .deps import get_current_user
from ..config import settings
from ..database import get_db
from ..memory import global_memory, orchestrator
from ..services import interview_opening, interview_pacing, interview_transcript
from ..services.email_service import send_invite_email
from ..services.screening_service import (
    _serialize_screening_result,
    parse_resume_and_generate_questions,
    screen_call_transcript,
)
from ..services.llmops import llmops_context
from ..services.llmops_identity import LLMOpsIdentity, get_llmops_identity

# Not blanket-protected in main.py — this router mixes platform-user routes
# (invite_candidate, screen_from_call, get_latest_screening_result_for_call:
# require Depends(get_current_user) individually below) with candidate-facing
# routes reached via an emailed invite link (start_screening, get_session,
# record_proctor_telemetry), where the long random session_id IS the access
# control — a candidate taking this interview was never a signed-in platform
# user and must not be forced to become one just to open their interview link.
router = APIRouter(prefix="/screening", tags=["screening"])

def _resume_on_file(db: Session, session_id: str) -> Optional[models.Candidate]:
    """The candidate behind an invite sent from Recruitment, when their resume
    is already stored — so the candidate doesn't have to upload it again.

    Found through the application (or scheduled interview) the invite was
    created for. Only a file inside the resumes folder counts; the file itself
    is never returned to the candidate's browser, only used server-side."""
    candidate_id = (
        db.query(models.Application.candidate_id).filter(models.Application.screening_session_id == session_id).scalar()
        or db.query(models.Interview.candidate_id).filter(models.Interview.screening_session_id == session_id).scalar()
    )
    cand = db.get(models.Candidate, candidate_id) if candidate_id else None
    if not cand or not cand.resume_file_path:
        return None
    from .recruitment import RESUME_DIR

    root = os.path.abspath(RESUME_DIR)
    path = os.path.abspath(cand.resume_file_path)
    if os.path.commonpath([path, root]) != root or not os.path.isfile(path):
        return None
    return cand


@router.post("/start")
async def start_screening(
    resume: Optional[UploadFile] = File(None),
    role_title: str = Form(...),
    jd_text: str = Form(""),
    session_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    if resume is not None and resume.filename:
        ext = os.path.splitext(resume.filename or "")[1].lower()
        if ext != ".pdf":
            raise HTTPException(status_code=400, detail="Only PDF resumes are supported.")
        content = await resume.read()
        if not content:
            raise HTTPException(status_code=400, detail="Uploaded resume file is empty.")
    else:
        # No upload: an invite from Recruitment uses the resume HR already has.
        on_file = _resume_on_file(db, session_id) if session_id else None
        if not on_file:
            raise HTTPException(status_code=400, detail="Please upload your resume (PDF) to start.")
        with open(on_file.resume_file_path, "rb") as fh:
            content = fh.read()
        if not content:
            raise HTTPException(status_code=400, detail="Please upload your resume (PDF) to start.")

    if not role_title.strip():
        raise HTTPException(status_code=400, detail="Role title is required.")

    # Shared/global memory: every real screening session that names a role
    # grows the Role table, so it's populated from actual usage rather than
    # needing to be seeded by hand.
    global_memory.upsert_role(role_title.strip(), jd_text=jd_text or "")

    session = None
    if session_id:
        session = db.query(models.ScreeningSession).filter(models.ScreeningSession.id == session_id).first()
        if session and session.status == "completed":
            raise HTTPException(status_code=409, detail="This interview has already been completed.")
        if session:
            # Orchestration layer: opens this interview's working-memory
            # session (Redis) keyed by the candidate's email, and registers
            # candidate<->role in graph memory — mirrors the Telephonic Agent's
            # wiring in api/telephonic.py so both conversational agents feed
            # the same memory tiers.
            orchestrator.start_session("screening", session.email, session.role_title, session_id=session_id)

    # Resume parsing + LLM calls take seconds; off the event loop so they
    # don't stall every other request and live interview WebSocket.
    result = await run_in_threadpool(parse_resume_and_generate_questions, content, role_title.strip(), jd_text or None)
    # Every interview opens with the same polite welcome (services/
    # interview_opening.py), never straight on a resume question.
    questions = result.get("questions") if isinstance(result, dict) else None
    if questions and isinstance(questions[0], dict):
        profile = result.get("resume_profile") or {}
        name = profile.get("candidate_name") if isinstance(profile, dict) else None
        questions[0]["text"] = interview_opening.greeting(name)
    if session:
        questions = result.get("questions") or []
        greeting = questions[0].get("text") if questions and isinstance(questions[0], dict) else None
        interview_transcript.record_start(db, session.id, greeting)
        if isinstance(result, dict):
            result["time_budget"] = interview_pacing.time_budget(db, session.id)
    return result


class InviteRequest(BaseModel):
    email: EmailStr
    role_title: str
    jd_text: Optional[str] = None
    # The interview's length (it runs until the time is used) and HR's own
    # questions, asked after the introduction - as for a scheduled interview.
    duration_minutes: Optional[int] = Field(None, ge=10, le=240)
    custom_questions: List[str] = Field(default_factory=list, max_length=20)
    question_mode: Optional[str] = Field(None, pattern="^(default|custom|mixed)$")

    @field_validator("custom_questions")
    @classmethod
    def _clean_questions(cls, value: List[str]) -> List[str]:
        out: List[str] = []
        for q in value:
            q = " ".join((q or "").split())[:500]
            if q and q not in out:
                out.append(q)
        return out


class InviteResponse(BaseModel):
    status: str  # "sent" | "failed"
    session_id: str
    interview_link: str
    message: str


def _invite_question_mode(payload: "InviteRequest") -> str:
    mode = payload.question_mode or ("mixed" if payload.custom_questions else "default")
    if mode in ("custom", "mixed") and not payload.custom_questions:
        raise HTTPException(status_code=400, detail="Add at least one question for the Custom or Mixed question mode.")
    if mode == "default":
        payload.custom_questions = []
    return mode


@router.post("/invite", response_model=InviteResponse)
def invite_candidate(payload: InviteRequest, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    if not payload.role_title.strip():
        raise HTTPException(status_code=400, detail="Role title is required.")

    session_id = str(uuid.uuid4())
    session = models.ScreeningSession(
        id=session_id,
        email=str(payload.email),
        role_title=payload.role_title.strip(),
        jd_text=payload.jd_text,
        status="invited",
        duration_minutes=payload.duration_minutes,
        custom_questions=payload.custom_questions or None,
        question_mode=_invite_question_mode(payload),
    )
    db.add(session)
    db.commit()

    interview_link = f"{settings.candidate_base_url}/screening-agent/session/{session_id}"
    sent = send_invite_email(str(payload.email), payload.role_title.strip(), interview_link)

    if not sent:
        return InviteResponse(
            status="failed",
            session_id=session_id,
            interview_link=interview_link,
            message="Session created, but the invite email could not be sent. Share the link manually.",
        )
    return InviteResponse(
        status="sent",
        session_id=session_id,
        interview_link=interview_link,
        message=f"Invite sent to {payload.email}.",
    )


@router.post("/from-call/{call_id}")
def screen_from_call(
    call_id: str,
    jd_text: Optional[str] = Form(None),
    identity: LLMOpsIdentity = Depends(get_llmops_identity),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Screening Agent step of Candidate -> Telephonic Agent -> Conversation
    -> Response Storage -> Screening Agent -> Screening Result: runs a
    JD-aligned analysis over a finished Telephonic Agent call and persists
    the result, so it's available to the Enterprise Orchestration Layer.

    jd_text is optional — if omitted, falls back to the matching Role's
    stored jd_text (global_memory, populated whenever a screening/telephonic
    session names that role), then to a generic role-title-only assessment
    if neither is available.
    """
    call = db.query(models.CallRecord).filter(models.CallRecord.id == call_id).first()
    if not call:
        raise HTTPException(status_code=404, detail=f"No call record found for call_id={call_id!r}")
    if not call.transcript:
        raise HTTPException(status_code=400, detail="This call has no transcript yet — it may still be in progress.")

    resolved_jd_text = jd_text
    if not resolved_jd_text:
        role = global_memory.get_role(call.role_title) if call.role_title else None
        resolved_jd_text = (role or {}).get("jd_text")

    with llmops_context(user_id=identity.user_id, session_id=identity.session_id, workflow_type="screening"):
        result = screen_call_transcript(
            call_id=call.id,
            candidate_name=call.candidate_name or "Unknown Candidate",
            role_title=call.role_title or "the open role",
            jd_text=resolved_jd_text,
            transcript=call.transcript,
            db=db,
        )

    # Enterprise Orchestration Layer: the JD-matched screening result is a
    # more meaningful "Telephonic Screening Score" than the raw call-demeanor
    # average, so fold it into that candidate's scorecard when one exists.
    orchestrator.record_screening_result_for_scorecard(call.candidate_name, result)

    return result


@router.get("/result/by-call/{call_id}")
def get_latest_screening_result_for_call(call_id: str, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Most recent Screening Result for a given Telephonic Agent call, if one has been run."""
    result = (
        db.query(models.ScreeningResult)
        .filter(models.ScreeningResult.call_id == call_id)
        .order_by(models.ScreeningResult.created_at.desc())
        .first()
    )
    if not result:
        raise HTTPException(status_code=404, detail="No screening result has been generated for this call yet.")
    return _serialize_screening_result(result)


@router.get("/session/{session_id}")
def get_session(session_id: str, db: Session = Depends(get_db)):
    session = db.query(models.ScreeningSession).filter(models.ScreeningSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="This interview link is invalid or has expired.")

    if session.status == "invited":
        session.status = "opened"
        db.commit()

    on_file = _resume_on_file(db, session.id)
    return {
        "session_id": session.id,
        "email": session.email,
        "role_title": session.role_title,
        "jd_text": session.jd_text,
        "status": session.status,
        "resume_on_file": bool(on_file),
        "resume_filename": (on_file.resume_filename or "resume.pdf") if on_file else None,
    }


class ProctorFlagIn(BaseModel):
    id: str
    type: str
    message: str
    timestamp: int


class ProctorTelemetryPayload(BaseModel):
    session_id: str
    timestamp: int
    flags: list[ProctorFlagIn] = []
    face_count: int = 1
    is_looking_away: bool = False
    is_reading: bool = False
    tab_switch_count: int = 0
    devtools_detected: bool = False
    paste_detected: bool = False
    multi_screen_detected: bool = False
    client_integrity_score: int = 100


# Server-enforced penalty weights
PENALTY_MAP = {
    "no_face": 15,
    "multi_face": 10,
    "looking_away": 5,
    "reading_detected": 10,
    "tab_switch": 5,
    "devtools_opened": 15,
    "paste_attempt": 8,
    "multi_screen": 10,
    "background_noise": 5,
    "cross_talk": 8,
}


# Most a flag type may take off in one interview, as in the browser
# (hooks/useProctoring.ts): natural glances and room noise must not drain a
# 30-minute interview's score. Tab switches are never capped; a second
# monitor counts once, and blocked shortcuts and pastes have a ceiling.
PENALTY_CAP = {
    "looking_away": 10,
    "reading_detected": 10,
    "background_noise": 10,
    "cross_talk": 16,
    "no_face": 30,
    "multi_face": 30,
    "multi_screen": 10,
    "devtools_opened": 15,
    "paste_attempt": 16,
}
# Natural eye movement (looking away, scanning) takes at most this much off
# together (ticket 0007436).
EYE_FLAGS = frozenset({"looking_away", "reading_detected"})
EYE_PENALTY_CAP = 10
# Signals inferred by camera/mic detection (which can be wrong) take at most
# this much off together; deliberate actions are never capped.
DETECTION_FLAGS = frozenset({"no_face", "multi_face", "looking_away", "reading_detected", "background_noise", "cross_talk"})
DETECTION_PENALTY_CAP = 30


def flag_points(flags) -> list[int]:
    """Points each flag takes off, in order, after the same caps as
    flag_deduction (so the report can show what every flag cost)."""
    taken: dict = {}
    points: list[int] = []
    for flag in flags:
        before = sum(taken.values())
        _apply_flag(taken, flag.type)
        points.append(sum(taken.values()) - before)
    return points


def _apply_flag(taken: dict, flag_type: str) -> None:
    penalty = PENALTY_MAP.get(flag_type, 5)
    cap = PENALTY_CAP.get(flag_type)
    if cap is not None:
        penalty = max(0, min(penalty, cap - taken.get(flag_type, 0)))
    if flag_type in DETECTION_FLAGS:
        detected = sum(v for k, v in taken.items() if k in DETECTION_FLAGS)
        penalty = max(0, min(penalty, DETECTION_PENALTY_CAP - detected))
    if flag_type in EYE_FLAGS:
        eyes = sum(v for k, v in taken.items() if k in EYE_FLAGS)
        penalty = max(0, min(penalty, EYE_PENALTY_CAP - eyes))
    taken[flag_type] = taken.get(flag_type, 0) + penalty


def flag_deduction(flags) -> int:
    return sum(flag_points(flags))


@router.post("/proctor/telemetry")
def record_proctor_telemetry(payload: ProctorTelemetryPayload, db: Session = Depends(get_db)):
    """
    Receives periodic signed/structured proctoring telemetry frames from the frontend.
    Validates violation claims and calculates the server-authoritative integrity score.
    """
    session = (
        db.query(models.ScreeningSession).filter(models.ScreeningSession.id == payload.session_id).first()
        if db is not None
        else None
    )
    if not session:
        # In setup/demo mode without saved session, return calculated verification
        total_deduction = flag_deduction(payload.flags)
        verified_score = max(0, 100 - total_deduction)
        return {
            "status": "acknowledged",
            "verified_integrity_score": verified_score,
            "flags_recorded": len(payload.flags),
        }

    # Recompute authoritative penalty deduction on server
    total_deduction = flag_deduction(payload.flags)

    if payload.devtools_detected:
        total_deduction += PENALTY_MAP["devtools_opened"]
    if payload.paste_detected:
        total_deduction += PENALTY_MAP["paste_attempt"]
    if payload.multi_screen_detected:
        total_deduction += PENALTY_MAP["multi_screen"]

    verified_integrity_score = max(0, 100 - total_deduction)

    return {
        "status": "recorded",
        "session_id": session.id,
        "verified_integrity_score": verified_integrity_score,
        "flags_count": len(payload.flags),
        "reading_flagged": payload.is_reading,
    }


@router.post("/screen-check")
async def screen_check(
    session_id: str = Form(...),
    frame: UploadFile = File(...),
    turn_index: Optional[int] = Form(None),
    signals: str = Form(""),
    db: Session = Depends(get_db),
):
    """One screenshot from a candidate who is sharing their screen (the
    interview room sends one every ~10 s). Checked by AI for signs of
    cheating; see services/screen_monitor.py. Candidate-facing, like
    /proctor/telemetry: the long random session_id is the access control.
    The reply tells the room whether this frame was flagged — never the
    model's full reasoning, which is for HR."""
    import json as _json

    from ..services import screen_monitor

    session = db.query(models.ScreeningSession).filter(models.ScreeningSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Interview session not found.")
    try:
        parsed = _json.loads(signals) if signals else {}
        client_signals = parsed if isinstance(parsed, dict) else {}
    except ValueError:
        client_signals = {}
    data = await frame.read(screen_monitor.MAX_FRAME_BYTES + 1)
    try:
        check = await run_in_threadpool(
            screen_monitor.record_check, db, session, data, turn_index=turn_index, signals=client_signals
        )
    except screen_monitor.CheckRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return {
        "status": check.status,
        "flagged": check.status == screen_monitor.STATUS_FLAGGED,
        "label": screen_monitor.CATEGORIES.get(check.category or "", None) if check.status == screen_monitor.STATUS_FLAGGED else None,
        "next_in_seconds": screen_monitor.CAPTURE_INTERVAL_SECONDS,
    }
