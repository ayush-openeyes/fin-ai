"""Field-level encryption for candidate and identity PII, transcripts and offers (oe-crypto).

DBAs and developers must not see candidates' phone numbers, identity details,
resumes, interview transcripts or offered salary. Keys live in OpenBao:
kek-recruit-pii, and kek-hr-comp for salary (docs/FIELD_ENCRYPTION.md).

FIELD_ENCRYPTION_MODE: off (default, behaviour unchanged) | dual | encrypted.
With the mode on, startup refuses to continue unless the KMS works.

If the oe-crypto package is not installed, the models fall back to plain
columns and any mode other than `off` is an error.
"""
from __future__ import annotations

import os

KEY_ID = "fin-ai.recruit-pii"
KEK = "kek-recruit-pii"

try:
    from oe_crypto import Domain
    from oe_crypto.app import AppEncryption

    SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - only on images without the SDK
    SDK_AVAILABLE = False


def mode() -> str:
    return (os.environ.get("FIELD_ENCRYPTION_MODE") or "off").strip().lower()


class _PlainOnly:
    """Stand-in descriptor without the SDK: plaintext passthrough in `off` mode."""

    def __init__(self, plain_attr: str | None = None) -> None:
        self.plain_attr = plain_attr

    def __set_name__(self, owner, name):
        self.name = name

    def _check(self):
        if mode() != "off":
            raise RuntimeError("FIELD_ENCRYPTION_MODE is not off but the oe_crypto package is not installed")

    def __get__(self, obj, owner=None):
        if obj is None:
            return self
        self._check()
        return getattr(obj, self.plain_attr) if self.plain_attr else None

    def __set__(self, obj, value):
        self._check()
        if self.plain_attr:
            setattr(obj, self.plain_attr, value)


class _Fallback:
    def encrypted_field(self, column_attr, **kwargs):
        return _PlainOnly()

    def transitional_field(self, plain_attr, secure_attr):
        return _PlainOnly(plain_attr)

    def crypto_keys_table(self, metadata):
        from sqlalchemy import Column, DateTime, Integer, String, Table, Text, func
        return Table(
            "crypto_keys", metadata,
            Column("key_id", String(64), primary_key=True), Column("version", Integer, primary_key=True),
            Column("purpose", String(16), nullable=False, default="enc"), Column("kek_name", String(128), nullable=False),
            Column("wrapped_dek", Text, nullable=False), Column("status", String(16), nullable=False, default="active"),
            Column("created_at", DateTime(timezone=True), server_default=func.now()),
        )

    def init(self, engine, crypto_keys_table, **kwargs):
        if mode() != "off":
            raise RuntimeError("FIELD_ENCRYPTION_MODE is not off but the oe_crypto package is not installed")
        return "off"


enc = AppEncryption("fin-ai", key_id=KEY_ID, kek=KEK, mode=mode) if SDK_AVAILABLE else _Fallback()
HR_COMP = Domain("fin-ai.hr-comp", kek="kek-hr-comp") if SDK_AVAILABLE else None


def lookup_key(index: str, digits: str | None) -> str | None:
    """Value stored in the *_key matching columns (phone_key) and compared in WHERE clauses.

    Off: the normalized digits, as before. On: a keyed blind index (HMAC, hex), so exact
    matching still works but the column no longer reveals the number. Every writer and
    every lookup must go through this function, and `backfill` re-keys existing rows.
    """
    if not digits:
        return None
    if mode() == "off" or not SDK_AVAILABLE:
        return digits
    return enc.field_crypto.blind_index(enc.domain, index, digits, "digits").hex()


# -- HR-only salary (FIELD_OWNER_KEYS, docs/OWNER_BOUND_KEYS.md) -------------------------
#
# Offer salaries go on a reader key, finai-hrcomp-r-readers: the app's AppRole may wrap
# with it but never unwrap, so the app, its workers, DBAs and developers cannot read them.
# Only a person signed in through Keycloak whose token carries the EXISTING realm role
# hr or superadmin (OpenBao checks the signed claim: jwt role finai-hr) can. Nobody is
# assigned anything by hand. Everything else stays on the app key, because the workers
# need it with no one signed in (resume parsing, calls, fraud checks, transcripts).

import contextlib  # noqa: E402
import logging  # noqa: E402

log = logging.getLogger("finai.field_crypto")

KMS_COOKIE = "finai_kms"
_COOKIE_AAD = b"fin-ai kms cookie v1"


def owner_keys_enabled() -> bool:
    return (os.environ.get("FIELD_OWNER_KEYS") or "").strip().lower() == "true" and mode() == "encrypted"


if SDK_AVAILABLE:
    from oe_crypto import access
    from oe_crypto.errors import AccessDeniedError, KeyUnavailableError
    from oe_crypto.field import RoleDomain
    from oe_crypto.sqlalchemy_ext import EncryptedField

    PAY_READERS = RoleDomain(HR_COMP, key_prefix="finai.hrcomp.r", kek_prefix="finai-hrcomp-r")

    class _SalaryField(EncryptedField):
        """Writes under the HR-only reader key while FIELD_OWNER_KEYS is on, else under the
        app's hr-comp key as before. Reads follow whatever key each value carries."""

        @property
        def domain(self):
            return PAY_READERS if owner_keys_enabled() else HR_COMP

        @domain.setter
        def domain(self, _value):  # set by EncryptedField.__init__; the property decides
            pass
else:  # pragma: no cover
    PAY_READERS = None


def salary_field(column_attr: str):
    """Offer salary. A caller who may not read it gets None, and a None written back for a
    value the caller could not read is ignored, so a form cannot erase it."""
    if not SDK_AVAILABLE:
        return enc.encrypted_field(column_attr, kind="json")
    return _SalaryField(column_attr, kind="json", domain=HR_COMP, locked_as=None)


def is_locked(obj, field_name: str) -> bool:
    """True when the stored value exists but the current caller cannot read it (metadata
    plus one cached unwrap attempt; never raises)."""
    if not SDK_AVAILABLE or not owner_keys_enabled():
        return False
    from oe_crypto.sqlalchemy_ext import field_of

    f = field_of(type(obj), field_name)
    try:
        return bool(f._stored_is_locked(obj))
    except Exception:
        return False


def _cookie_key() -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    from .api.auth import _JWT_SIGNING_KEY  # the key that signs this app's own sessions

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_COOKIE_AAD).derive(_JWT_SIGNING_KEY.encode())


def seal_kms_cookie(token: str, user_id: str, ttl: int) -> str:
    import base64
    import json
    import time

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    body = json.dumps({"t": token, "u": str(user_id), "exp": int(time.time()) + int(ttl)}).encode()
    nonce = os.urandom(12)
    return base64.urlsafe_b64encode(nonce + AESGCM(_cookie_key()).encrypt(nonce, body, _COOKIE_AAD)).decode()


def open_kms_cookie(value: str | None) -> tuple[str, str] | None:
    """(token, user_id) from a cookie this app sealed and that has not expired; else None."""
    import base64
    import json
    import time

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not value:
        return None
    try:
        raw = base64.urlsafe_b64decode(value.encode())
        data = json.loads(AESGCM(_cookie_key()).decrypt(raw[:12], raw[12:], _COOKIE_AAD))
    except Exception:  # tampered, truncated, or sealed under an old signing key
        return None
    if int(data.get("exp", 0)) <= time.time() or not data.get("t"):
        return None
    return data["t"], data.get("u", "")


def kms_sign_in(kc_access_token: str | None, user) -> dict | None:
    """Exchange the Keycloak access token for an OpenBao HR token. Only people whose token
    carries hr/superadmin get one; everyone else gets None (salaries stay locked for them,
    nothing else changes). Never raises."""
    kms = enc.kms if SDK_AVAILABLE else None
    if not owner_keys_enabled() or not kc_access_token or kms is None or not hasattr(kms, "login_jwt"):
        return None
    role = os.environ.get("OE_KMS_JWT_ROLE_HR", "finai-hr")
    try:
        got = kms.login_jwt(role, kc_access_token, mount=os.environ.get("OE_KMS_JWT_MOUNT", "jwt"))
    except AccessDeniedError:
        log.info("KMS: user %s is not HR; salaries stay locked for them", getattr(user, "id", "?"))
        return None
    except KeyUnavailableError as exc:
        log.warning("KMS sign-in unavailable for user %s: %s", getattr(user, "id", "?"), exc)
        return None
    log.info("KMS sign-in for user %s with role %s", getattr(user, "id", "?"), role)
    return {"token": got["token"], "ttl": got["ttl"] or 8 * 3600}


def kms_sign_out(cookie_value: str | None) -> None:
    opened = open_kms_cookie(cookie_value)
    kms = enc.kms if SDK_AVAILABLE else None
    if not opened or kms is None:
        return
    try:
        if hasattr(kms, "revoke_token"):
            kms.revoke_token(opened[0])
        enc.field_crypto.keyring.forget_caller(access.Caller(opened[0]))
    except Exception:
        log.warning("KMS sign-out failed", exc_info=True)


def confirm_caller(user_id) -> None:
    """Activate the request's KMS token, but only if it was sealed for this same user."""
    if SDK_AVAILABLE and owner_keys_enabled():
        access.confirm(str(user_id))


class KmsCallerMiddleware:
    """Binds the KMS token from the cookie to the request (inactive until confirm_caller)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not SDK_AVAILABLE or not owner_keys_enabled():
            return await self.app(scope, receive, send)
        from starlette.requests import HTTPConnection

        opened = open_kms_cookie(HTTPConnection(scope).cookies.get(KMS_COOKIE))
        handle = access.bind(opened[0], subject=opened[1]) if opened else access.bind(None)
        try:
            return await self.app(scope, receive, send)
        finally:
            access.reset(handle)


def as_system():
    return access.as_system() if SDK_AVAILABLE else contextlib.nullcontext()
