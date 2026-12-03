# HR-only offer salaries

`FIELD_ENCRYPTION_MODE=encrypted` (docs/FIELD_ENCRYPTION.md) keeps values out of the
database, but the backend can still read everything with its own OpenBao credentials.
`FIELD_OWNER_KEYS=true` takes **offer salaries** out of the app's reach:

| Data | Key | Who can read it |
|---|---|---|
| `offers.salary` | `finai-hrcomp-r-readers` (key id `finai.hrcomp.r.readers`) | HR only |
| Candidate phone and resume, identity records, fraud results, transcripts | app key, unchanged | the app: workers parse resumes, place calls, run fraud checks and analyse transcripts with no one signed in |

The app's AppRole may **wrap** with the salary key but never **unwrap** it, so the
backend, its workers, DBAs and anyone holding its credentials cannot read salaries.

## Who is "HR"

OpenBao decides this from the signed Keycloak access token, not from Fin AI's database.
Anyone whose token carries the **existing** realm role `hr` or `superadmin` logs in to
OpenBao with JWT role `finai-hr`. `admin` is not HR. Nobody is assigned a role by hand;
it works the same in production once merged.

## How it works

* At the Keycloak callback, HR people's access token is exchanged for an OpenBao token.
  It is sealed (AES-GCM, key derived from `JWT_SECRET_KEY`) in the httpOnly cookie
  `finai_kms`, bound to the user id. Everyone else gets no cookie.
* `KmsCallerMiddleware` binds it to the request, and `get_current_user` confirms it
  belongs to the signed-in user.
* Anyone allowed to create an offer can still set its salary (write-only). Offer
  responses carry `salary: null, salary_locked: true` for callers who may not read it.
  The page shows "Salary visible to HR only".
* The `candidate.offer_created` activity no longer copies the amount into its summary or
  payload. Those columns are plain text that every viewer of the candidate could read.

## Rollout (per environment)

1. Back up the database. Rebuild the image with oe-crypto 0.4.0 or later.
2. OpenBao, for this app only:
   * app policy: encrypt and rewrap on `finai-hrcomp-r-*`; decrypt and datakey denied;
   * `oe-hr-finai-hrcomp-r-<env>`: decrypt on `finai-hrcomp-r-*`;
   * JWT role `finai-hr` (`bound_claims` `/realm_access/roles`: `hr`, `superadmin`).

   The source of truth is oe-crypto `deploy/openbao/domains.json` (`finai-hrcomp-r`).
3. Set `FIELD_OWNER_KEYS=true` and `OE_KMS_JWT_MOUNT=<jwt mount>` for the backend and the
   worker, then restart.
4. `python scripts/owner_keys.py move --yes`, then `python scripts/owner_keys.py status`.

Rollback: restore the backup and set `FIELD_OWNER_KEYS=false`.
