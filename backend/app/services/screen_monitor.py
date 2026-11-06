"""AI screen monitoring for screening interviews.

While a candidate shares their screen, the interview room sends one frame
every ~10 seconds. Each frame is checked by a vision model for signs of
cheating — an AI assistant, a search for the answer, pasted or prepared
answers, someone helping over chat or remote control — and the result is
stored as a ScreenCheck. Flagged checks keep their frame as evidence; clear
frames are discarded once checked.

Analyzers, in order: Gemini vision, then Groq's vision-capable model, then
local OCR with a short keyword list (so a model outage degrades the check
rather than switching it off). A frame that looks the same as the previous
one is not re-analyzed. Nothing here ever raises to the interview: a failed
check is recorded as "unchecked".

Neutral by design, like the speaker monitor: a flag is an observation for HR
to review, not a conclusion about the candidate.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

logger = logging.getLogger(__name__)

CAPTURE_INTERVAL_SECONDS = 10
#: Frames closer together than this are refused (a client sending too fast).
MIN_SECONDS_BETWEEN_CHECKS = 7
#: ~2 hours of checks at the normal interval; past that the session is capped.
MAX_CHECKS_PER_SESSION = 720
MAX_FRAME_BYTES = 3 * 1024 * 1024
MAX_FRAME_EDGE = 1280
#: Perceptual-hash distance at or below which two frames count as the same screen.
UNCHANGED_DISTANCE = 4
FLAG_CONFIDENCE = 0.6

FRAME_DIR = os.path.join("uploads", "screen_checks")

GEMINI_VISION_MODELS = ("gemini-2.5-flash",)
GROQ_VISION_MODEL = "qwen/qwen3.8-27b"

STATUS_FLAGGED = "flagged"
STATUS_CLEAR = "clear"
STATUS_UNCHANGED = "unchanged"
STATUS_UNCHECKED = "unchecked"

#: What a flag can be about. Labels are what HR sees.
CATEGORIES: Dict[str, str] = {
    "ai_assistant": "AI assistant on screen",
    "search_engine": "Searching for the answer",
    "copy_paste": "Copying or pasting answer text",
    "notes_or_document": "Prepared notes or a document with answers",
    "messaging_or_remote_help": "Chat or remote help from someone else",
    "other": "Other suspicious activity",
}

SYSTEM_PROMPT = (
    "You review screenshots from a candidate's shared screen during a live job interview, "
    "to spot possible cheating for a human reviewer. The interview web app itself (an AI "
    "interviewer, a video tile, captions, an answer box) being on screen is normal and expected. "
    "Flag only what you can actually see, never guess: "
    "an AI chatbot or assistant (ChatGPT, Gemini, Claude, Copilot chat, Perplexity, etc.) — ai_assistant; "
    "a web search or Q&A site looked up for the question (Google results, Stack Overflow, etc.) — search_engine; "
    "answer text being copied or pasted, a clipboard manager, text selected for copying from another window — copy_paste; "
    "notes, a document or slides containing prepared answers — notes_or_document; "
    "a chat app (WhatsApp, Slack, Teams, Telegram...) with someone feeding answers, or a remote-desktop/screen-control tool — messaging_or_remote_help; "
    "anything else that clearly helps the candidate answer dishonestly — other. "
    "An ordinary desktop, an unrelated idle app, or a code editor the candidate is typing in themselves is NOT cheating. "
    'Reply with JSON only: {"cheating": true|false, "category": one of '
    '["ai_assistant","search_engine","copy_paste","notes_or_document","messaging_or_remote_help","other","none"], '
    '"confidence": 0.0-1.0, "reason": "one short sentence naming what is visible"}.'
)

# Offline fallback: unmistakable on-screen names only (OCR is noisy, so this
# list is deliberately short and specific).
_OCR_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("ai_assistant", re.compile(r"\b(chat\s?gpt|chat\.openai|gemini\.google|claude\.ai|perplexity|copilot)\b", re.I)),
    ("messaging_or_remote_help", re.compile(r"\b(anydesk|teamviewer|whatsapp web|web\.whatsapp)\b", re.I)),
    ("search_engine", re.compile(r"\b(stackoverflow|stack overflow|google search)\b", re.I)),
]


# ── Frames ───────────────────────────────────────────────────────────────

class FrameRejected(ValueError):
    pass


def load_frame(data: bytes) -> Tuple[Image.Image, bytes]:
    """Decode an uploaded frame (JPEG/PNG/WebP), downscale it, and return the
    image plus a compact JPEG of it. Rejects anything that isn't an image."""
    if not data:
        raise FrameRejected("Empty frame.")
    if len(data) > MAX_FRAME_BYTES:
        raise FrameRejected("Frame too large.")
    try:
        img = Image.open(io.BytesIO(data))
        if img.format not in ("JPEG", "PNG", "WEBP"):
            raise FrameRejected("Frame must be a JPEG, PNG or WebP image.")
        img.load()
    except FrameRejected:
        raise
    except Exception as exc:  # truncated or not an image at all
        raise FrameRejected("Frame is not a readable image.") from exc
    img = img.convert("RGB")
    img.thumbnail((MAX_FRAME_EDGE, MAX_FRAME_EDGE))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=70)
    return img, buf.getvalue()


def frame_hash(img: Image.Image) -> str:
    """64-bit difference hash: tiny for storage, stable across re-encoding."""
    small = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = list(small.getdata())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if px[row * 9 + col] > px[row * 9 + col + 1] else 0)
    return f"{bits:016x}"


def hash_distance(a: Optional[str], b: Optional[str]) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


# ── Analyzers ────────────────────────────────────────────────────────────

def _context_text(signals: Dict[str, Any], question: Optional[str]) -> str:
    parts = []
    if question:
        parts.append(f"Interview question being answered: {question[:500]}")
    events = [str(e) for e in (signals.get("events") or [])][:10]
    if events:
        parts.append("Browser events in the last few seconds: " + ", ".join(events))
    return ("\n".join(parts) + "\n") if parts else ""


def parse_verdict(text: str) -> Dict[str, Any]:
    """Model reply -> {cheating, category, confidence, reason}, defensively."""
    match = re.search(r"\{.*\}", text or "", re.S)
    data = json.loads(match.group(0)) if match else {}
    category = str(data.get("category") or "none")
    if category not in CATEGORIES:
        category = "none" if category == "none" else "other"
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0))))
    except (TypeError, ValueError):
        confidence = 0.0
    cheating = bool(data.get("cheating")) and category != "none"
    return {
        "cheating": cheating,
        "category": category if cheating else None,
        "confidence": confidence,
        "reason": str(data.get("reason") or "")[:500],
    }


# The google-genai SDK defaults to API v1, which rejects system instructions
# ("Developer instruction is not enabled for api version v1"), so every screen
# check failed and fell through to Groq. Vision checks use their own v1beta
# client; the shared text client is left as it is.
_vision_clients: Dict[str, Any] = {}


def _gemini_vision_client(api_key: str):
    if api_key not in _vision_clients:
        from google import genai
        from google.genai import types

        _vision_clients[api_key] = genai.Client(api_key=api_key, http_options=types.HttpOptions(api_version="v1beta"))
    return _vision_clients[api_key]


# Groq is the AI interviewer's own provider. As a screen-check fallback every
# 10 s per interview it ran the shared key into 429 cooldowns, delaying the
# interviewer's replies, so it is used at most once a minute across all
# interviews; OCR covers the rest.
GROQ_FALLBACK_MIN_INTERVAL_SECONDS = 60
_groq_next_allowed = 0.0


def _gemini(jpeg: bytes, context: str) -> Tuple[Dict[str, Any], str]:
    from google.genai import types

    from .key_manager import is_rate_limit_error, key_manager

    key = key_manager.get_next_key("gemini")
    if key is None:
        raise RuntimeError("no Gemini key available")
    client = _gemini_vision_client(key.api_key)
    last: Exception | None = None
    for model in GEMINI_VISION_MODELS:
        try:
            response = client.models.generate_content(
                model=model,
                contents=[types.Part.from_bytes(data=jpeg, mime_type="image/jpeg"), context + "Review this screenshot."],
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT, response_mime_type="application/json", temperature=0.0
                ),
            )
            return parse_verdict(response.text or ""), f"gemini:{model}"
        except Exception as exc:  # noqa: BLE001 - try the next model / analyzer
            if is_rate_limit_error(exc):
                key_manager.mark_cooldown(key)
            last = exc
    raise RuntimeError(f"Gemini vision failed: {last}")


def _groq(jpeg: bytes, context: str) -> Tuple[Dict[str, Any], str]:
    import time

    import requests

    from .key_manager import key_manager

    global _groq_next_allowed
    now = time.monotonic()
    if now < _groq_next_allowed:
        raise RuntimeError("Groq screen-check fallback is rate-limited (kept free for the interviewer)")
    _groq_next_allowed = now + GROQ_FALLBACK_MIN_INTERVAL_SECONDS
    key = key_manager.get_next_key("groq")
    if key is None:
        raise RuntimeError("no Groq key available")
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {key.api_key}"},
        json={
            "model": GROQ_VISION_MODEL,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": context + "Review this screenshot. Reply with the JSON only."},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}},
                    ],
                },
            ],
        },
        timeout=30,
    )
    if response.status_code == 429:
        key_manager.mark_cooldown(key)
    response.raise_for_status()
    text = response.json()["choices"][0]["message"]["content"]
    # Reasoning models may think aloud before the JSON; parse_verdict finds it.
    return parse_verdict(re.sub(r"<think>.*?</think>", "", text, flags=re.S)), f"groq:{GROQ_VISION_MODEL}"


def _ocr(img: Image.Image) -> Tuple[Dict[str, Any], str]:
    import pytesseract

    text = pytesseract.image_to_string(img)
    for category, pattern in _OCR_PATTERNS:
        found = pattern.search(text)
        if found:
            return {
                "cheating": True,
                "category": category,
                "confidence": FLAG_CONFIDENCE,
                "reason": f'"{found.group(0)}" is visible on screen (text recognition).',
            }, "ocr"
    return {"cheating": False, "category": None, "confidence": 0.0, "reason": ""}, "ocr"


def analyze(img: Image.Image, jpeg: bytes, signals: Dict[str, Any], question: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(verdict, analyzer). verdict is None when no analyzer could run."""
    context = _context_text(signals, question)
    for name, fn in (("gemini", lambda: _gemini(jpeg, context)), ("groq", lambda: _groq(jpeg, context))):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - fall through to the next analyzer
            logger.warning("[screen-monitor] %s analyzer failed: %s", name, exc)
    try:
        return _ocr(img)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[screen-monitor] OCR fallback failed: %s", exc)
    return None, "none"


# ── Recording ────────────────────────────────────────────────────────────

class CheckRefused(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _current_question(session: Any, turn_index: Optional[int]) -> Optional[str]:
    transcript = session.transcript if isinstance(session.transcript, list) else []
    questions = [t.get("text") for t in transcript if isinstance(t, dict) and t.get("role") == "interviewer"]
    if not questions:
        return None
    if turn_index is not None and 0 <= turn_index < len(questions):
        return questions[turn_index]
    return questions[-1]


def record_check(
    db: Any,
    session: Any,
    data: bytes,
    *,
    turn_index: Optional[int],
    signals: Dict[str, Any],
    analyzer=None,
) -> Any:
    """Checks one frame for a live session and stores the result. Raises
    CheckRefused for a closed session, a client sending too fast, or a bad frame."""
    from ..models import ScreenCheck

    if session.status in ("completed", "expired", "cancelled"):
        raise CheckRefused(409, "This interview has ended.")
    previous = (
        db.query(ScreenCheck)
        .filter(ScreenCheck.session_id == session.id)
        .order_by(ScreenCheck.captured_at.desc())
        .first()
    )
    now = datetime.now(timezone.utc)
    if previous is not None and _aware(previous.captured_at) and now - _aware(previous.captured_at) < timedelta(
        seconds=MIN_SECONDS_BETWEEN_CHECKS
    ):
        raise CheckRefused(429, "Screen checks are taken every 10 seconds.")
    if db.query(ScreenCheck).filter(ScreenCheck.session_id == session.id).count() >= MAX_CHECKS_PER_SESSION:
        raise CheckRefused(429, "Screen check limit reached for this interview.")
    try:
        img, jpeg = load_frame(data)
    except FrameRejected as exc:
        raise CheckRefused(400, str(exc)) from exc

    digest = frame_hash(img)
    check = ScreenCheck(
        id=str(uuid.uuid4()),
        session_id=session.id,
        captured_at=now,
        turn_index=turn_index,
        frame_hash=digest,
        client_signals=signals or None,
    )
    if previous is not None and previous.status != STATUS_UNCHECKED and hash_distance(previous.frame_hash, digest) <= UNCHANGED_DISTANCE:
        # Same screen as last time: carry the previous finding forward without
        # another model call, but don't count it as a new flag.
        check.status = STATUS_UNCHANGED
        check.category, check.confidence = previous.category, previous.confidence
        check.reason = previous.reason
        check.analyzer = previous.analyzer
    else:
        verdict, used = (analyzer or analyze)(img, jpeg, signals or {}, _current_question(session, turn_index))
        check.analyzer = used
        if verdict is None:
            check.status = STATUS_UNCHECKED
        elif verdict["cheating"] and verdict["confidence"] >= FLAG_CONFIDENCE:
            check.status = STATUS_FLAGGED
            check.category, check.confidence, check.reason = verdict["category"], verdict["confidence"], verdict["reason"]
            folder = os.path.join(FRAME_DIR, session.id)
            os.makedirs(folder, exist_ok=True)
            check.frame_path = os.path.join(folder, f"{check.id}.jpg")
            with open(check.frame_path, "wb") as fh:
                fh.write(jpeg)
        else:
            check.status = STATUS_CLEAR
            check.confidence, check.reason = verdict["confidence"], verdict["reason"] or None
    db.add(check)
    db.commit()
    return check


# ── Summary (HR report, Ingenium snapshot) ───────────────────────────────

def summarize(db: Any, session_id: str) -> Dict[str, Any]:
    """Counts and flagged incidents for one interview. status: not_enabled
    (no screen was shared), clear, or flagged."""
    from ..models import ScreenCheck

    rows = (
        db.query(ScreenCheck)
        .filter(ScreenCheck.session_id == session_id)
        .order_by(ScreenCheck.captured_at.asc())
        .all()
    )
    if not rows:
        return {"status": "not_enabled", "checks": 0, "flagged": 0, "unchecked": 0, "categories": {}, "incidents": [], "flagged_turns": []}
    flagged = [r for r in rows if r.status == STATUS_FLAGGED]
    categories: Dict[str, int] = {}
    for r in flagged:
        categories[r.category or "other"] = categories.get(r.category or "other", 0) + 1
    return {
        "status": STATUS_FLAGGED if flagged else STATUS_CLEAR,
        "checks": len(rows),
        "flagged": len(flagged),
        "unchecked": sum(1 for r in rows if r.status == STATUS_UNCHECKED),
        "categories": categories,
        "flagged_turns": sorted({r.turn_index for r in flagged if r.turn_index is not None}),
        "incidents": [
            {
                "id": r.id,
                "captured_at": _aware(r.captured_at).isoformat() if r.captured_at else None,
                "turn_index": r.turn_index,
                "category": r.category,
                "label": CATEGORIES.get(r.category or "other", CATEGORIES["other"]),
                "confidence": r.confidence,
                "reason": r.reason,
                "analyzer": r.analyzer,
                "has_frame": bool(r.frame_path and os.path.exists(r.frame_path)),
                "client_signals": r.client_signals,
            }
            for r in flagged
        ],
    }


def brief(db: Any, session_id: str) -> Optional[Dict[str, Any]]:
    """Compact form for the Ingenium snapshot (no frames, no ids)."""
    s = summarize(db, session_id)
    if s["status"] == "not_enabled":
        return None
    top = s["incidents"][0] if s["incidents"] else None
    return {
        "status": s["status"],
        "checks": s["checks"],
        "flagged": s["flagged"],
        "categories": {CATEGORIES.get(k, k): v for k, v in s["categories"].items()},
        "flagged_answers": [t + 1 for t in s["flagged_turns"]],
        "first_reason": top["reason"] if top else None,
    }
