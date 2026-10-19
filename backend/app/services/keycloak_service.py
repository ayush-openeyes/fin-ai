"""Keycloak SSO for Fin AI, following the same backend-driven Authorization
Code + PKCE pattern as the other OpenEyes internal tools (see
/srv/internal tools/assessor/backend/app/services/keycloak_service.py).

The Keycloak token is verified once, at login, and then exchanged for Fin AI's
own session JWT (api/auth.py::create_access_token), so get_current_user and
everything behind it stay unaware of which sign-in path was used.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
from typing import Any, Optional

import jwt
import requests

from ..config import settings
from .. import models

# Realm role -> Fin AI role for a user's FIRST sign-in only. An existing
# user's role is never changed by login, because an hr_admin may have set it
# by hand in-app.
_ROLE_MAP = {
    "superadmin": models.HR_ADMIN,
    "admin": models.HR_ADMIN,
    "hr": models.HR_ADMIN,
    "manager": models.HIRING_MANAGER,
    "teamlead": models.HIRING_MANAGER,
}

_jwks_cache: dict[str, Any] = {"keys": [], "fetched_at": 0.0}


class KeycloakAuthError(RuntimeError):
    pass


def _endpoint(path: str) -> str:
    return f"{settings.KEYCLOAK_ISSUER.rstrip('/')}/protocol/openid-connect/{path}"


def callback_url() -> str:
    """Must match a redirect URI registered on the `finai` client exactly."""
    return f"{settings.FINAI_PUBLIC_URL.rstrip('/')}/api/v1/auth/kc/callback"


def create_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def build_auth_url(state: str, nonce: str, challenge: str) -> str:
    """The browser visits Keycloak itself, so an SSO session already opened
    from Board (or any other tool) signs the user in with no login form."""
    params = {
        "client_id": settings.KEYCLOAK_CLIENT_ID,
        "redirect_uri": callback_url(),
        "response_type": "code",
        "scope": "openid profile email",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{_endpoint('auth')}?{urllib.parse.urlencode(params)}"


def logout_url() -> str:
    params = {
        "client_id": settings.KEYCLOAK_CLIENT_ID,
        "post_logout_redirect_uri": f"{settings.FINAI_PUBLIC_URL.rstrip('/')}/",
    }
    return f"{_endpoint('logout')}?{urllib.parse.urlencode(params)}"


def exchange_code(code: str, verifier: str) -> dict:
    """Back-channel only: the client secret and tokens never reach the browser."""
    if not settings.KEYCLOAK_CLIENT_SECRET:
        raise KeycloakAuthError("Keycloak sign-in is not configured (KEYCLOAK_CLIENT_SECRET is empty).")
    try:
        resp = requests.post(
            _endpoint("token"),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": callback_url(),
                "client_id": settings.KEYCLOAK_CLIENT_ID,
                "client_secret": settings.KEYCLOAK_CLIENT_SECRET,
                "code_verifier": verifier,
            },
            timeout=10,
        )
    except requests.RequestException as exc:
        raise KeycloakAuthError("Could not reach Keycloak.") from exc
    if resp.status_code != 200:
        raise KeycloakAuthError("Keycloak rejected the sign-in code.")
    return resp.json()


def _fetch_jwks(force: bool = False) -> list:
    stale = time.time() - _jwks_cache["fetched_at"] > 3600
    if force or stale or not _jwks_cache["keys"]:
        resp = requests.get(_endpoint("certs"), timeout=5)
        resp.raise_for_status()
        _jwks_cache["keys"] = resp.json()["keys"]
        _jwks_cache["fetched_at"] = time.time()
    return _jwks_cache["keys"]


def verify_access_token(token: str) -> dict:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError as exc:
        raise KeycloakAuthError("Malformed Keycloak token.") from exc

    kid = header.get("kid")
    key_data = next((k for k in _fetch_jwks() if k.get("kid") == kid), None)
    if key_data is None:
        key_data = next((k for k in _fetch_jwks(force=True) if k.get("kid") == kid), None)
    if key_data is None:
        raise KeycloakAuthError("Keycloak token signed with an unknown key.")

    try:
        claims = jwt.decode(
            token,
            jwt.PyJWK.from_dict(key_data).key,
            algorithms=[header.get("alg", "RS256")],
            issuer=settings.KEYCLOAK_ISSUER,
            # Checked explicitly below: Keycloak also lists "account" in aud.
            options={"verify_aud": False},
        )
    except jwt.InvalidTokenError as exc:
        raise KeycloakAuthError("Invalid or expired Keycloak token.") from exc

    # Reject tokens minted for another app, so one app's leaked client secret
    # can't become a credential for Fin AI.
    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud] if aud else []
    if settings.KEYCLOAK_CLIENT_ID not in audiences and claims.get("azp") != settings.KEYCLOAK_CLIENT_ID:
        raise KeycloakAuthError("Keycloak token was not issued for Fin AI.")
    return claims


def id_token_nonce(id_token: str) -> Optional[str]:
    """Unverified read is safe: this id_token came straight from Keycloak over
    the authenticated back-channel, never through the browser."""
    parts = id_token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("nonce")
    except Exception:
        return None


def has_access(claims: dict) -> bool:
    return settings.KEYCLOAK_REQUIRED_GROUP in (claims.get("groups") or [])


def initial_role(claims: dict) -> str:
    # _ROLE_MAP is in priority order, so a user holding both "manager" and
    # "admin" gets the broader role.
    realm_roles = set(claims.get("realm_access", {}).get("roles", []))
    for kc_role, role in _ROLE_MAP.items():
        if kc_role in realm_roles:
            return role
    return models.RECRUITER
