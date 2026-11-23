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
