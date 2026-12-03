#!/usr/bin/env python3
"""Operator CLI for HR-only offer salaries (FIELD_OWNER_KEYS, docs/OWNER_BOUND_KEYS.md).

Run inside the backend container with the app's environment
(FIELD_ENCRYPTION_MODE=encrypted, FIELD_OWNER_KEYS=true, OE_KMS_*):

    python scripts/owner_keys.py status         # counts only
    python scripts/owner_keys.py move --yes     # move salaries still on the app key to the HR-only key

Runs with no person's token: it reads salaries that are still on the app key and seals
them under finai-hrcomp-r-readers, which the app can never read back. Idempotent. Never
prints values.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oe_crypto import access  # noqa: E402
from oe_crypto.sqlalchemy_ext import reencrypt  # noqa: E402

from app import field_crypto, models  # noqa: E402
from app.database import SessionLocal, engine  # noqa: E402
from app.field_crypto import HR_COMP, enc  # noqa: E402


def status() -> None:
    fc = enc.field_crypto
    hr = app_key = 0
    with SessionLocal() as db:
        for (blob,) in db.query(models.Offer.salary_enc).filter(models.Offer.salary_enc.isnot(None)):
            kv = fc.key_version_of(blob)
            if kv and field_crypto.PAY_READERS.is_role_sealed(kv[0]):
                hr += 1
            else:
                app_key += 1
        total = db.query(models.Offer).count()
    print(f"offers: {total}; salaries on the HR-only key: {hr}; still on the app key: {app_key}")


def move() -> None:
    with access.as_system():
        stats = reencrypt(SessionLocal, models.Offer, ["salary"], log=lambda m: None)
    print(f"salaries moved to the HR-only key: {stats['reencrypted']} (already there: {stats['owner_bound']})")


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd not in ("status", "move"):
        sys.exit(__doc__)
    if not field_crypto.owner_keys_enabled():
        sys.exit("FIELD_ENCRYPTION_MODE=encrypted and FIELD_OWNER_KEYS=true are required")
    enc.init(engine, models.crypto_keys, extra_domains=(HR_COMP,))
    if cmd == "move" and "--yes" not in sys.argv:
        sys.exit("move seals salaries under a key the app cannot read back. Take a backup, then add --yes.")
    {"status": status, "move": move}[cmd]()


if __name__ == "__main__":
    main()
