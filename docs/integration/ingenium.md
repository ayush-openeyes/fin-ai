# Ingenium ↔ Fin AI bridge

> The same document lives in both repositories:
> Ingenium `docs/integration/finai.md` and Fin AI `docs/integration/ingenium.md`.
> Branches: Ingenium `feat/finai-integration`, Fin AI `feat/ingenium-integration`.

## What it does

Ingenium is the ATS and the system of record: jobs, candidates, applications
and **stages**. Fin AI does the AI work: resume ATS/JD scoring, fraud checks
and AI screening interviews. A recruiter in Ingenium asks Fin AI for that work
from the candidate's profile and sees the results there. Fin AI's own
recruitment panel keeps a mirror of the jobs and analysed applications.

**Rule: Fin AI recommends, a person decides.** Nothing Fin AI sends can
reject, hire or move a candidate backwards in Ingenium. The one exception,
off by default, is `FINAI_STAGE_NUDGES`. With it on, a Fin AI screening invite
moves a candidate forward from Applied to Screening.

## What syncs

| In Ingenium | In Fin AI | When |
|---|---|---|
| Job request created/approved | — (an approval workflow Fin AI has no concept of) | — |
| Job created (incl. by HR accepting a job request), edited, closed | Role created/updated (`active` → `open`) | within a sync interval |
| Candidate added to a job | Candidate + application, AI-scored | on **Run AI analysis**, or automatically with `FINAI_AUTO_ANALYZE=true` (PDF resume required) |
| Interview scheduled / moved / completed / cancelled | Interview + timeline entry (notes are not sent) | once the application is in Fin AI; earlier interviews are sent at link time |
| Stage moved | Stage mirrored | once the application is in Fin AI |
| — | AI scores, fraud scan, screening invite/result | sent back to Ingenium's "Fin AI insights" panel |

## Who owns what

| Data | Owner | The other side |
|---|---|---|
| Jobs, candidates, applications, stages | Ingenium | Fin AI mirrors jobs, and the stage of each application it has analysed |
| AI scores, fraud scans, screening sessions | Fin AI | Ingenium stores each result as a read-only "insight" |
| Users and sign-in | Keycloak (unchanged) | No user records cross the bridge |

No field is written by both sides.

## Flows

```
Recruiter clicks "Run AI analysis" in Ingenium
  └─ finai_outbox ──signed POST (loopback)──▶ Fin AI /api/v1/integrations/ingenium/events
        └─ creates the role if it doesn't exist yet, stores the PDF, queues Fin AI's normal resume pipeline
Fin AI relay thread (every INGENIUM_SYNC_INTERVAL_SECONDS)
  ├─ upload parsed  → links the two applications → "application.linked" (with scores)
  ├─ upload failed  → "analysis.failed"
  ├─ new activity on a linked application → forwarded (fraud scan, invite, …)
  └─ screening session completed → "candidate.screening_completed"
        └─ ingenium_outbox ──signed POST──▶ Ingenium /api/v1/integrations/finai/events
              └─ finai_insights → "Fin AI insights" panel on the application card
Ingenium bridge loop (every FINAI_SYNC_INTERVAL_SECONDS)
  ├─ job created/edited      → "job.upserted"             → Fin AI role updated
  ├─ linked app stage moved  → "application.stage_changed" → Fin AI stage mirrored
  ├─ interview on linked app → "interview.upserted"       → Fin AI interview mirrored
  └─ new application (FINAI_AUTO_ANALYZE=true, PDF resume) → "action.requested: analyze"
```

"Fraud check" and "Send AI screening invite" become available once an
application is linked. They run Fin AI's own `trigger_fraud_scan` and
`send_screening_invite` handlers as the service user
`ingenium-integration@system.invalid`. That user can't sign in, because no
Google or Keycloak account can have that domain.

## Safety properties

| Property | How |
|---|---|
| Off means absent | Without the enable flag, a secret of 32 or more characters and an org allowlist, no loop starts, both webhooks return 404, and the panel renders nothing. |
| Only listed organizations | Each side checks the Ingenium org id against its own allowlist on every event. |
| Authenticated | HMAC-SHA256 over `direction.timestamp.body`. Because the direction is signed, a captured request can't be replayed the other way. |
| Replay-proof | Requests are refused when their timestamp is more than 5 minutes off. Each event id is applied at most once (`finai_insights.event_id` and `ingenium_inbound_events` are unique). |
| Ordered | Stage and job events carry a version (the source row's `updated_at` in µs). Fin AI skips any event older than the last one it applied, so a retried old event can't overwrite newer data. |
| Delivered, or visibly not | A delivery counts only when the receiver replies with the bridge's JSON acknowledgement. A 200 from some other app's page (for example a mistyped URL hitting a catch-all) stays queued with the error recorded. Redirects are never followed. Retries back off from 15 s up to 1 h, and an event goes `dead` after 8 attempts or on a permanent 4xx (400/404/409/410/413/422). |
| Transport | Plain `http://` is only sent to loopback unless the operator opts in (`*_ALLOW_PLAIN_HTTP`). If the URL is refused, events stay queued, so nothing is lost. |
| No double emails | Fin AI records an action's event id *before* running it. A redelivery is a no-op, and a failed action removes the record so it can be retried. |
| Narrow payloads | A job is sent as title, department, location, description, requirements and status. A candidate is sent as name, email and phone. The PDF resume goes only with an explicit "Run AI analysis". Pay, notes and sourcing data never leave Ingenium. |
| Isolation from existing code | Only new tables. No existing table, column or row is altered. No hooks in existing write paths: each side reads the other's existing audit trail. |
| Not rate-limiting real users | Ingenium's webhook is exempt from the global per-IP limit. Behind nginx every client shares 127.0.0.1, so bridge traffic would otherwise use up the bucket recruiters share. The HMAC check still runs before any database work. |
| Safe links | The panel renders Fin AI's deep link only if it's an absolute http(s) URL. |

New tables. **Ingenium:** `finai_outbox`, `finai_insights`, `finai_links`,
`finai_sync_state`. **Fin AI:** `ingenium_links`, `ingenium_inbound_events`,
`ingenium_outbox`, `ingenium_sync_state`.

## Connectivity (verified 2026-10-19)

- **Ingenium → Fin AI:** `http://127.0.0.1:8200/api/v1/integrations/ingenium/events`.
  Fin AI's backend is published on the host's loopback only, so this traffic
  never leaves the machine. It's accepted without any opt-in.
- **Fin AI → Ingenium:** Fin AI runs in Docker, where `127.0.0.1` is the
  container itself, and Ingenium listens on the host's `127.0.0.1:8051` only.
  The only route from the container today is nginx:
  - `http://200.141.8.130/ingenium/api/v1/integrations/finai/events` reaches
    Ingenium. `200.141.8.130` is bound to `lo` on this host
    (`ip route get 200.141.8.130` → `local … dev lo`), so the kernel delivers
    it locally and it never goes out on the wire. Because it's plain HTTP to a
    non-loopback name, it requires `INGENIUM_ALLOW_PLAIN_HTTP=true`.
  - **There is no HTTPS route to Ingenium.** Neither HTTPS vhost
    (`rag-dynamic-200-141-8-130.sslip.io`, `myopeneyes.com`) proxies
    `/ingenium/api/`.
  - **Do not use `https://myopeneyes.com/ingenium/...`.** That host's
    catch-all returns 200 with Board's SPA page. The bridge now refuses to
    treat that as delivery, but the events would never arrive.

**Optional, needs separate approval (not applied):** HTTPS for the webhook
only. Add this to the `rag-dynamic-200-141-8-130.sslip.io` HTTPS server
block, run `nginx -t`, then reload:

```nginx
location = /ingenium/api/v1/integrations/finai/events {
    client_max_body_size 1m;
    proxy_pass http://127.0.0.1:8051/api/v1/integrations/finai/events;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Then use `INGENIUM_EVENTS_URL=https://rag-dynamic-200-141-8-130.sslip.io/ingenium/api/v1/integrations/finai/events`
and drop `INGENIUM_ALLOW_PLAIN_HTTP`. Only that one path is exposed.

## Configuration

**Ingenium** (environment of `ingenium-api.service`, i.e. `apps/api/.env`):

| Variable | Default | Production value |
|---|---|---|
| `FINAI_INTEGRATION_ENABLED` | `false` | `true` when enabling |
| `FINAI_INTEGRATION_SECRET` | empty | shared secret (32 or more characters) |
| `FINAI_INTEGRATION_ORG_IDS` | empty | comma-separated Ingenium org ids |
| `FINAI_EVENTS_URL` | `http://127.0.0.1:8200/api/v1/integrations/ingenium/events` | keep |
| `FINAI_PUBLIC_URL` | `http://200.141.8.130/finai` | Fin AI's browser URL (deep-link fallback) |
| `FINAI_SYNC_INTERVAL_SECONDS` | `30` | keep |
| `FINAI_STAGE_NUDGES` | `false` | keep `false` unless agreed |
| `FINAI_AUTO_ANALYZE` | `false` | `true` to analyse every new candidate automatically (one paid LLM call each; never backfills) |
| `FINAI_ALLOW_PLAIN_HTTP` | `false` | keep `false` (the loopback URL doesn't need it) |
| `FINAI_REQUEST_TIMEOUT_SECONDS`, `FINAI_MAX_ATTEMPTS` | `8`, `8` | keep |

**Fin AI** (`/srv/internal tools/fin-ai/.env`, read by the backend container):

| Variable | Default | Production value |
|---|---|---|
| `INGENIUM_INTEGRATION_ENABLED` | `False` | `True` when enabling |
| `INGENIUM_INTEGRATION_SECRET` | empty | the same secret |
| `INGENIUM_ORG_IDS` | empty | the same org ids |
| `INGENIUM_EVENTS_URL` | empty | `http://200.141.8.130/ingenium/api/v1/integrations/finai/events` (or the HTTPS URL above) |
| `INGENIUM_ALLOW_PLAIN_HTTP` | `False` | `True` only with the host-local HTTP URL |
| `INGENIUM_SYNC_INTERVAL_SECONDS` | `20` | keep |
| `INGENIUM_SERVICE_USER_EMAIL` | `ingenium-integration@system.invalid` | keep |

Generate the secret once:
`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
Store it only in the two env files, never in git.

## Migration order (Ingenium)

Chain: `0019_round_evaluation_criteria → 0020_kc_token_sessions → 0021_finai_integration`.

- **Production's database is at `0020_kc_token_sessions`** (checked read-only
  on 2026-10-19). Deploying runs exactly one migration, `0021`, which creates
  the four `finai_*` tables and touches nothing else.
- `0020` is committed on `feat/kc-native-login` (`2a0830a`), and
  `feat/finai-integration` includes it through a merge (`f031b4e`). `0021`
  follows `0020` as of `f189f87`.
- Rehearsed on a throwaway Postgres: from `0020`, `upgrade head` runs only
  `0021`; `downgrade -1` drops only the `finai_*` tables (`kc_token_sessions`
  stays); upgrading again is clean.
- `apps/api/tests/test_migration_chain.py` fails if Alembic ever has more than
  one head, or if `0021` stops following `0020`. Run it before every deploy.
- Before deploying, `alembic current` must print `0020_kc_token_sessions`. If
  it prints anything else, stop and investigate before running
  `alembic upgrade head`.

Fin AI needs no manual migration: startup `create_all()` creates the new
tables. `e1a7c3f9b2d4` keeps the Alembic chain complete and skips tables that
already exist.

## Enabling (when approved)

1. **Deploy both branches with every flag off.** Users see no change.
   - Ingenium: deploy `feat/finai-integration` (it already contains
     `feat/kc-native-login`), then `alembic current` (expect
     `0020_kc_token_sessions`), then `alembic upgrade head` (runs only
     `0021`), then `npm run build:web`, then restart `ingenium-api.service`.
   - Fin AI: rebuild and restart the backend container. Its tables are created
     on startup.
2. Check that the bridge is still off: `POST …/integrations/finai/events`
   returns 404 on Ingenium and `GET …/integrations/ingenium/status` returns 404
   on Fin AI.
3. Put the configuration above in both env files with `*_ENABLED` still off.
4. Turn on Fin AI first, then Ingenium, restarting each. Logs should show
   `[ingenium] relay started` and `finai_bridge_started`. A
   `*_not_started` or `*_url_refused` warning names what's missing.
5. Smoke test on one candidate with a PDF resume: **Run AI analysis**. Within
   about a minute the panel shows the analysis. Watch both outboxes (queries
   below).

## Turning it off / rollback

- **Pause** (no data change): set either side's `*_ENABLED=false` and restart
  it. Queued events wait in the outboxes and resume on re-enable. Mark rows
  `dead` to discard them instead.
- **Remove the code**: revert the merge. Bridge tables left behind are inert.
- **Remove the tables:**
  - Ingenium: `alembic downgrade 0020_kc_token_sessions` drops only the
    `finai_*` tables.
  - Fin AI: `alembic downgrade d8e2f4a6b1c3`, or drop the four `ingenium_*`
    tables. The service user `ingenium-integration@system.invalid` and any
    mirrored roles and applications are ordinary Fin AI data. Remove them by
    hand only if wanted.
- Nothing in either product's existing tables needs restoring: the bridge
  never alters them, apart from Fin AI rows it creates through Fin AI's own
  handlers.

## Operating

```sql
-- Ingenium: stuck or dead events
SELECT id, event_type, status, attempts, last_error FROM finai_outbox
 WHERE status <> 'sent' ORDER BY id DESC LIMIT 50;
UPDATE finai_outbox SET status='pending', attempts=0, next_attempt_at=now() WHERE id=<id>;  -- replay

-- Fin AI: same, other direction
SELECT id, event_type, status, attempts, last_error FROM ingenium_outbox
 WHERE status <> 'sent' ORDER BY id DESC LIMIT 50;
```

| Symptom | Likely cause |
|---|---|
| Retrying with `HTTP 401` | Secrets differ, or a server clock is skewed by more than 5 min |
| `dead` with `HTTP 404` | The other side's org allowlist is missing the org, or its bridge is off |
| `…not a bridge acknowledgement` | The events URL points at the wrong app (e.g. `myopeneyes.com`) |
| `finai_events_url_refused` / `[ingenium] not sending` | Plain HTTP to a non-loopback host without the opt-in |
| `dead` with "needs a PDF resume" | The candidate's resume is .docx. Fin AI accepts PDF only |
| Analysis queued but never linked | Fin AI's Celery worker or LLM is down. Check `resume_uploads.status` |
| Stage event retried with 503 | Fin AI is still processing that resume. It applies on retry |

## Known limits (v1)

- Fin AI's copy of an application is created by "Run AI analysis", or
  automatically for new applications with `FINAI_AUTO_ANALYZE=true`. Fin AI
  builds candidates from a PDF resume, so applications without one stay
  Ingenium-only. Auto-analysis looks at an application once, when it is
  created: a resume uploaded afterwards needs the button.
- Interview notes and job-request details stay in Ingenium by design.
- On first enable, every existing job of the listed orgs is mirrored into
  Fin AI (200 per pass). Mirrored roles are ownerless there, so only Fin AI's
  `hr_admin` and `recruiter` users see them. Fin AI's relay starts from
  "now" and doesn't replay older history.
- `roles.title` is globally unique in Fin AI, so a clashing Ingenium job title
  gets an ` (Ingenium #<id>)` suffix there.
- Fin AI dedupes candidates by email globally. If two listed Ingenium orgs
  have the same person, Fin AI keeps one candidate record (the applications
  stay separate). List a single org until Fin AI gains tenant scoping.
- Telephonic screening and background verification aren't exposed in
  Ingenium yet. Their results are forwarded if run from Fin AI's panel.
- The contract file is hand-synced:
  Ingenium `apps/api/app/services/finai/contract.py` ↔ Fin AI
  `backend/app/integrations/ingenium/contract.py`. Change both together and
  bump `CONTRACT_VERSION`.
