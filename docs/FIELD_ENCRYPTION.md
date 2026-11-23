# Field-level encryption (oe-crypto, wave 3: recruitment)

**DBAs and developers must not see candidates' phone numbers, identity details, resumes, interview transcripts or offered salary.** The backend encrypts them, so the database stores ciphertext only. There are two OpenBao keys: `kek-recruit-pii` and `kek-hr-comp` (salary). The `fin-ai` AppRole may use only these two.

## What is encrypted

| Table | Columns | Key |
|---|---|---|
| `fraud_scans` | `result` (identity-check JSON: Aadhaar, PAN, IFSC findings) | `fin-ai.recruit-pii` |
| `identity_records` | `phone`, `date_of_birth`, `bank_account_last4` | `fin-ai.recruit-pii` |
| `call_records`, `screening_sessions` | `transcript` | `fin-ai.recruit-pii` |
| `candidates` | `phone`, `resume_text` | `fin-ai.recruit-pii` |
| `offers` | `salary` | `fin-ai.hr-comp` |

- **How it's wired:** the LeaveDesk pattern, with the code names unchanged. `app/field_crypto.py` holds the setup, and the startup step in `app/main.py` adds the `*_enc` columns and initializes encryption. When the mode is on, that init refuses to start if the KMS is unusable.
- **Phone matching keys:** `candidates.phone_key` and `identity_records.phone_key` (duplicate and fraud blocking) go through `lookup_key()`. With encryption on they hold a keyed HMAC, so exact matching works but the column no longer shows the number. Run `rekey-phones` after `backfill`.
- **SQLite or Postgres:** this works on the current SQLite database. Moving fin-ai's main database to Postgres is a separate change.

**Not encrypted in this wave** (follow-ups):
- **Scores:** AI screening scores (`communication_score`, `ats_score`, ...).
- **Name and email blocking keys:** `name_key`, `email_key`.
- **Messages and memory:** `whatsapp_messages`, `episodic_memory` (the latter is in the separate Postgres database).
- **Voice embeddings.**
- **Committed resume text:** `backend/__resume_text.txt` is in the repository (plan Phase −1).

## Commands

Run `python scripts/field_encryption.py` from `backend/` with the app environment. It has `status`, `backfill`, `rekey-phones`, `contract --yes`, `rotate-dek --yes`, `reencrypt` and `rewrap`.

## Rollout

1. **Deploy with `off`.**
2. **Dual.** Set `dual`, restart, then run `backfill` and `rekey-phones`.
3. **Verify.** Check by hand:
   - candidate upload and dedupe;
   - the fraud scan;
   - the Ingenium bridge;
   - offers.
4. **Encrypted.** Set `encrypted`.
5. **Contract.** Take a backup, then run `contract --yes`.
6. **Purge.** `VACUUM`, and re-take backups of `policy_engine.db`.

## Verified (23 Nov 2026, in the `finai-testing-backend` image)

- **Suite with encryption off:** 496 passed, the same as the baseline.
- **Suite with `FIELD_ENCRYPTION_MODE=encrypted`:** 496 passed. One test was updated to compare `phone_key` with `lookup_key()`, because the value is a blind index when encryption is on.
- **`tests/test_field_encryption.py`:** checks the raw rows, the salary key, and phone matching through the blind index.
