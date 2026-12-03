import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

import jwt
import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..services import admin_console_role, keycloak_service
from .. import models
from .. import field_crypto

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

# Google's own tokeninfo endpoint validates the ID token's signature and
# expiry for us — good enough for a POC-scale login gate without pulling in
# google-auth just to re-verify a JWT locally (same "fastest POC stack"
# tradeoff used elsewhere in this backend).
GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

JWT_ALGORITHM = "HS256"

# Falls back to a random per-process key if JWT_SECRET_KEY isn't set (see
# config.py) rather than refusing to boot — matches this app's "empty =
# not configured, fail soft with a clear log line" convention used for every
# other integration. The tradeoff: every process restart invalidates all
# existing sessions when running on the generated key, so this must never be
# relied on outside local dev.
if settings.JWT_SECRET_KEY:
    _JWT_SIGNING_KEY = settings.JWT_SECRET_KEY
else:
    _JWT_SIGNING_KEY = secrets.token_hex(32)
    logger.warning(
        "[Auth] JWT_SECRET_KEY is not set — generated a random per-process key. "
        "All sessions will be invalidated on the next restart. Set JWT_SECRET_KEY "
        "in .env for any deployed environment."
    )


def create_access_token(user: "models.User") -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user.id,
        "email": user.email,
        "iat": now,
        "exp": now + timedelta(days=settings.JWT_EXPIRE_DAYS),
    }
    return jwt.encode(payload, _JWT_SIGNING_KEY, algorithm=JWT_ALGORITHM)


class GoogleLoginRequest(BaseModel):
    id_token: str


class AuthUserOut(BaseModel):
    email: str
    name: Optional[str] = None
    picture: Optional[str] = None


class AuthResponse(BaseModel):
    user: AuthUserOut
    unique_user_count: int
    access_token: str


@router.post("/google", response_model=AuthResponse)
def google_login(payload: GoogleLoginRequest, db: Session = Depends(get_db)):
    try:
        resp = requests.get(
            GOOGLE_TOKENINFO_URL, params={"id_token": payload.id_token}, timeout=8
        )
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Could not reach Google to verify the sign-in.")

    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired Google sign-in token.")

    claims = resp.json()
    if settings.GOOGLE_CLIENT_ID and claims.get("aud") != settings.GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=401, detail="Token was not issued for this app.")
    if claims.get("email_verified") not in ("true", True):
        raise HTTPException(status_code=401, detail="Google account email is not verified.")

    email = (claims.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Google account has no email.")

    user = db.query(models.User).filter(models.User.email == email).first()
    now = datetime.now(timezone.utc)
    if user is None:
        user = models.User(
            id=str(uuid.uuid4()),
            email=email,
            name=claims.get("name"),
            picture=claims.get("picture"),
            login_count=1,
            last_login_at=now,
        )
        db.add(user)
    else:
        user.name = claims.get("name") or user.name
        user.picture = claims.get("picture") or user.picture
        user.login_count = (user.login_count or 0) + 1
        user.last_login_at = now

    # Seed the first hr_admin(s) from config (see Settings.HR_ADMIN_EMAILS).
    admin_emails = {e.strip().lower() for e in settings.HR_ADMIN_EMAILS.split(",") if e.strip()}
    if email in admin_emails and user.role != models.HR_ADMIN:
        user.role = models.HR_ADMIN
        logger.info("[Auth] %s promoted to hr_admin via HR_ADMIN_EMAILS", email)
    # A role an administrator picked for Fin AI on the admin console wins.
    if admin_console_role.apply(user):
        logger.info("[Auth] %s given role %s by the admin console", email, user.role)
    db.commit()

    unique_user_count = db.query(models.User).count()
    return AuthResponse(
        user=AuthUserOut(email=user.email, name=user.name, picture=user.picture),
        unique_user_count=unique_user_count,
        access_token=create_access_token(user),
    )


# ── Keycloak SSO ────────────────────────────────────────────────────────────
# GET /auth/kc/start → Keycloak (silent if an SSO session already exists, e.g.
# when launched from Board) → GET /auth/kc/callback, which issues the same
# local session JWT as Google sign-in and hands it to the frontend's
# /auth/callback page in the URL fragment (fragments never reach a server log).

_KC_STATE_COOKIE = "finai_kc_flow"
_KC_FLOW_TTL = timedelta(minutes=10)


def _frontend_url(path: str) -> str:
    return f"{settings.FINAI_PUBLIC_URL.rstrip('/')}{path}"


def _safe_return_to(value: Optional[str]) -> str:
    # Only same-app relative paths: an absolute or protocol-relative URL here
    # would turn sign-in into an open redirect.
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def _callback_error(message: str) -> RedirectResponse:
    resp = RedirectResponse(_frontend_url("/auth/callback#" + urlencode({"error": message})), status_code=302)
    resp.delete_cookie(_KC_STATE_COOKIE, path="/")
    return resp


@router.get("/kc/start")
def keycloak_start(return_to: Optional[str] = None):
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier, challenge = keycloak_service.create_pkce_pair()
    flow = jwt.encode(
        {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "return_to": _safe_return_to(return_to),
            "exp": datetime.now(timezone.utc) + _KC_FLOW_TTL,
        },
        _JWT_SIGNING_KEY,
        algorithm=JWT_ALGORITHM,
    )
    resp = RedirectResponse(keycloak_service.build_auth_url(state, nonce, challenge), status_code=302)
    # SameSite=Lax is sent on Keycloak's top-level redirect back to us.
    resp.set_cookie(
        _KC_STATE_COOKIE, flow, max_age=int(_KC_FLOW_TTL.total_seconds()),
        httponly=True, samesite="lax", path="/",
        secure=settings.FINAI_PUBLIC_URL.startswith("https://"),
    )
    return resp


@router.get("/kc/callback")
def keycloak_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
):
    if error:
        return _callback_error(f"Keycloak sign-in was cancelled ({error}).")
    try:
        flow = jwt.decode(request.cookies.get(_KC_STATE_COOKIE, ""), _JWT_SIGNING_KEY, algorithms=[JWT_ALGORITHM])
    except jwt.InvalidTokenError:
        return _callback_error("Your sign-in attempt expired. Please try again.")
    if not code or not state or not secrets.compare_digest(state, flow.get("state", "")):
        return _callback_error("Sign-in state mismatch. Please try again.")

    try:
        tokens = keycloak_service.exchange_code(code, flow["verifier"])
        if keycloak_service.id_token_nonce(tokens.get("id_token", "")) != flow.get("nonce"):
            raise keycloak_service.KeycloakAuthError("Sign-in nonce mismatch.")
        claims = keycloak_service.verify_access_token(tokens.get("access_token", ""))
    except keycloak_service.KeycloakAuthError as exc:
        logger.warning("[Auth] Keycloak sign-in failed: %s", exc)
        return _callback_error(str(exc))

    email = (claims.get("email") or "").strip().lower()
    if not email:
        return _callback_error("Your OpenEyes account has no email address.")
    if not keycloak_service.has_access(claims):
        logger.info("[Auth] %s denied: not in %s", email, settings.KEYCLOAK_REQUIRED_GROUP)
        return _callback_error("Your account hasn't been given access to Fin AI. Ask an admin to grant it.")

    name = claims.get("name") or claims.get("preferred_username")
    user = db.query(models.User).filter(models.User.email == email).first()
    now = datetime.now(timezone.utc)
    if user is None:
        user = models.User(
            id=str(uuid.uuid4()), email=email, name=name,
            role=keycloak_service.initial_role(claims),
            login_count=1, last_login_at=now,
        )
        db.add(user)
    else:
        user.name = name or user.name
        user.login_count = (user.login_count or 0) + 1
        user.last_login_at = now
    admin_emails = {e.strip().lower() for e in settings.HR_ADMIN_EMAILS.split(",") if e.strip()}
    if email in admin_emails and user.role != models.HR_ADMIN:
        user.role = models.HR_ADMIN
        logger.info("[Auth] %s promoted to hr_admin via HR_ADMIN_EMAILS", email)
    # A role an administrator picked for Fin AI on the admin console wins.
    if admin_console_role.apply(user):
        logger.info("[Auth] %s given role %s by the admin console", email, user.role)
    db.commit()

    fragment = urlencode({
        "token": create_access_token(user),
        "email": user.email,
        "name": user.name or "",
        "count": db.query(models.User).count(),
        "next": flow.get("return_to", "/"),
    })
    resp = RedirectResponse(_frontend_url("/auth/callback#" + fragment), status_code=302)
    resp.delete_cookie(_KC_STATE_COOKIE, path="/")
    # HR-only salaries (FIELD_OWNER_KEYS): people whose Keycloak token carries hr or
    # superadmin get an OpenBao token, sealed in an httpOnly cookie bound to their user id.
    # Everyone else gets no cookie and sees salaries as locked.
    kms_session = field_crypto.kms_sign_in(tokens.get("access_token"), user)
    field_crypto.kms_sign_out(request.cookies.get(field_crypto.KMS_COOKIE))
    if kms_session:
        resp.set_cookie(
            field_crypto.KMS_COOKIE,
            field_crypto.seal_kms_cookie(kms_session["token"], user.id, kms_session["ttl"]),
            max_age=int(kms_session["ttl"]), httponly=True, samesite="lax", path="/",
            secure=settings.FINAI_PUBLIC_URL.startswith("https://"),
        )
    else:
        resp.delete_cookie(field_crypto.KMS_COOKIE, path="/")
    return resp


class AdminConsoleRoleIn(BaseModel):
    email: str
    role: Optional[str] = None


@router.post("/admin-console-role")
def admin_console_role_push(payload: AdminConsoleRoleIn, request: Request, db: Session = Depends(get_db)):
    """Receives a per-app role change from the OpenEyes admin console.

    Server-to-server only: the console calls the published port on the host's
    loopback. Requires the shared APP_ROLE_PUSH_SECRET, and refuses anything
    nginx forwarded (it always adds X-Forwarded-For / X-Real-IP), so this is
    not usable from the public site even with the secret.
    """
    secret = settings.APP_ROLE_PUSH_SECRET
    given = request.headers.get("x-app-role-secret", "")
    if not secret or not secrets.compare_digest(given.encode(), secret.encode()):
        raise HTTPException(status_code=403, detail="forbidden")
    if request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip"):
        raise HTTPException(status_code=403, detail="forbidden")

    email = payload.email.strip().lower()
    role = payload.role or None
    if not email:
        raise HTTPException(status_code=400, detail="email is required")
    if role is not None and role not in admin_console_role.ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {sorted(admin_console_role.ROLES)}")

    admin_console_role.set_pinned_role(email, role)
    user = db.query(models.User).filter(models.User.email == email).first()
    applied = False
    if user is not None and role is not None and user.role != role:
        user.role = role
        db.commit()
        applied = True
    logger.info("[Auth] admin console set %s -> %s (user row updated: %s)", email, role, applied)
    return {"email": email, "role": role, "userUpdated": applied}


@router.get("/kc/logout")
def keycloak_logout():
    """Ends the shared OpenEyes SSO session, not just Fin AI's local one."""
    return RedirectResponse(keycloak_service.logout_url(), status_code=302)


@router.get("/stats")
def auth_stats(db: Session = Depends(get_db)):
    """Lets a returning (already-signed-in-locally) visitor refresh the
    unique-tester count without forcing them through Google sign-in again."""
    return {"unique_user_count": db.query(models.User).count()}
