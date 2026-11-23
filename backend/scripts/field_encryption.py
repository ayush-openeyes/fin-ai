#!/usr/bin/env python3
"""Operator CLI for fin-ai field encryption (docs/FIELD_ENCRYPTION.md). Run from backend/
with the app's environment (DATABASE_URL, FIELD_ENCRYPTION_MODE, OE_KMS_*):

    python scripts/field_encryption.py status | backfill | contract --yes | rotate-dek --yes | reencrypt | rewrap
    python scripts/field_encryption.py rekey-phones     # mode dual|encrypted: phone_key -> blind index

Run `rekey-phones` right after `backfill`: until then, duplicate matching by phone misses rows
whose phone_key still holds digits. Never prints values.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models  # noqa: E402
from app.database import SessionLocal, engine  # noqa: E402
from app.field_crypto import HR_COMP, enc, lookup_key  # noqa: E402
from app.services.fraud_identity import _normalize_phone_digits  # noqa: E402
from app.services.recruitment_service import normalize_phone  # noqa: E402

FIELDS = {
    "fraud_scans": (models.FraudScan, ["result"]),
    "identity_records": (models.IdentityRecord, ["phone", "date_of_birth", "bank_account_last4"]),
    "call_records": (models.CallRecord, ["transcript"]),
    "screening_sessions": (models.ScreeningSession, ["transcript"]),
    "candidates": (models.Candidate, ["phone", "resume_text"]),
    "offers": (models.Offer, ["salary"]),
}
TABLES = {t: (m, {f: (f, f"{f}_enc") for f in fs}) for t, (m, fs) in FIELDS.items()}


def rekey_phones() -> None:
    if enc.mode() == "off":
        sys.exit("rekey-phones needs FIELD_ENCRYPTION_MODE=dual|encrypted")
    n = 0
    with SessionLocal() as s:
        for cand in s.query(models.Candidate).filter(models.Candidate.phone_key.isnot(None)):
            cand.phone_key = lookup_key("phone", normalize_phone(cand.phone))
            n += 1
        for rec in s.query(models.IdentityRecord).filter(models.IdentityRecord.phone_key.isnot(None)):
            digits = _normalize_phone_digits(rec.phone)
            rec.phone_key = lookup_key("phone7", digits[-7:]) if len(digits) >= 7 else None
            n += 1
        s.commit()
    print(f"re-keyed {n} phone_key values")


if __name__ == "__main__":
    if sys.argv[1:2] == ["rekey-phones"]:
        models.crypto_keys.metadata.create_all(bind=engine, tables=[models.crypto_keys])
        enc.init(engine, models.crypto_keys, extra_domains=(HR_COMP,))
        rekey_phones()
    else:
        from oe_crypto.cli import run
        enc_init = enc.init
        enc.init = lambda e, t, **kw: enc_init(e, t, extra_domains=(HR_COMP,), **kw)  # warm the salary key too
        run(enc, engine=engine, session_factory=SessionLocal, crypto_keys=models.crypto_keys, tables=TABLES)
