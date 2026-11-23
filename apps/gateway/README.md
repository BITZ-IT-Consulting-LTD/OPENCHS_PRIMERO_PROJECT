# BITZ Integration Gateway

The D3 outbound gateway (contract item 70). It receives authorised referral operations from OPENCHS and delivers them to the Primero CPIMS+ API v2 of the Lesotho deployment. It calls Primero directly; there is no OpenFN or X-Road in the path.

The design is in [docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md). It is the reference for every issue in Epic D3 (#60).

## Run it locally

Requirements: Docker with Compose v2.

```bash
cd apps/gateway
cp .env.example .env          # then set DB_PASSWORD, PRIMERO_PAYLOAD_KEYS and PRIMERO_UUID_NAMESPACE
docker compose up -d --build
curl http://localhost:8000/api/primero/v1/health
```

| Service | Role |
|---|---|
| `db` | PostgreSQL 16 (queue, ledger, audit) |
| `backend` | Django API for OPENCHS and the operator admin (gunicorn, port 8000). Runs the migrations on start |
| `primero_worker` | Delivery worker (`manage.py primero_worker`) |
| `redis` | Per-client rate-limit counters only. The queue, retries and outage state are in PostgreSQL (design section 3.1) |

With `PRIMERO_MOCK_ENABLED=True` (development only), a fake Primero API v2 is served at `/mock-primero/api/v2/`, and `.env.example` points the gateway at it with the synthetic mapping `primero/config/mock.mapping.yaml`.

## Demo

With the stack running:

```bash
scripts/demo.sh                      # one synthetic referral: queued -> delivered, with the Primero case ID
scripts/demo.sh lost_after_commit    # Primero saves the case but the reply is lost: unresolved -> reconciled -> delivered, one case
scripts/demo.sh referral_refused     # case created, referral refused: needs_action (referral_refused)
scripts/demo.sh unprocessable        # Primero rejects a field: needs_action (validation)
```

The script issues a client key, sets the mock scenario, posts `docs/examples/create_referral.json` to `POST /api/primero/v1/referrals`, polls `GET /operations/{id}` and verifies the audit chain. Other scenarios are listed in section 17.2 of the design.

## OPENCHS API and reference client

The inbound API lives under `/api/primero/v1/` (section 6 of the design): `GET /services`, `POST /referrals`, `POST /referrals/validate` (dry run), `POST /referrals/{ref}/updates`, `GET /referrals/{ref}`, `GET /operations/{id}`, `GET /health`. All errors share one envelope. `POST /referrals/validate` takes the same body as `POST /referrals`, needs no `Idempotency-Key` and answers 200 with `{"valid", "mapping_version", "sending_blocked", "issues": [{"path", "code"}]}`; nothing is stored or sent to Primero. `GET /services` returns both `mapping_version`/`version` and `label`/`name`.

`scripts/openchs_send_referral.py` (standard library only) reads cases from OPENCHS and sends or checks them. It needs `OPENCHS_URL`, `OPENCHS_USER`, `OPENCHS_PASSWORD`, `GATEWAY_URL` and `GATEWAY_KEY` in the environment.

```bash
scripts/openchs_send_referral.py --services                                   # list service codes
scripts/openchs_send_referral.py 31467 --service child_protection_service     # send one case
# check many cases against the active mapping; nothing is sent to Primero
scripts/openchs_send_referral.py 31467 31468 --ids-file ids.txt --service child_protection_service --check
```

`--check` prints one line per case (`valid`, or `path:code` list) and ends with a MISMATCH SUMMARY grouped by path and code. For the code fields (`case.cat_id_1`, `case.clients[0].contact_sex_id`, `case.clients[0].contact_location_id_2`) it also lists the offending OPENCHS code values with counts, which is the list of mapping rows to add. It never prints names, narratives or phone numbers.

To follow the same referrals in the browser, create an operator login and open the admin:

```bash
docker compose exec backend python manage.py primero_operator demo.operator   # prints a one-time password
```

- http://localhost:8000/admin/primero/status/ : readiness, mapping version, queue counts, workers, open alerts, settings (secrets shown only as set / not set) and a **Test connection** button.
- http://localhost:8000/admin/primero/operation/ : every operation with its status, step and error class. Open one to see each call to Primero and the audit trail. No payload or case content is shown.
- http://localhost:8000/admin/primero/referral/ : OPENCHS referral ↔ Primero case ID, linkage state.

## Connecting to a real Primero environment

No code changes are needed: connecting is configuration plus an approved mapping.

**What we need first**

| Item | From |
|---|---|
| Base URL of the Primero API (`https://<host>/api/v2`) and, if it uses a private CA, the CA bundle | Primero administrators |
| A dedicated integration account with the least-privilege role in design section 13 (create cases, write approved forms, refer, read own records; no export) | Primero administrators |
| Agreed target fields for the narrative and the ABR ID, the approved code tables (sex, protection concerns, locations) and the service list with a recipient user per service | Ministry and Primero administrators (#36, #38) |
| The gateway's outbound IP allowed by Primero, if they filter | Primero hosting |

**Steps**

1. In `.env`, set `PRIMERO_BASE_URL`, `PRIMERO_USERNAME`, `PRIMERO_PASSWORD` (and `PRIMERO_CA_BUNDLE` if needed), set `PRIMERO_MOCK_ENABLED=False` and `PRIMERO_MAPPING_FILE=primero/config/lesotho.mapping.yaml`. Apply with `docker compose up -d --force-recreate backend primero_worker`.
2. On the status page, click **Test connection**. It logs in and reads the form list, showing only success or failure, the error class and the latency.
3. Describe the instance:
   ```bash
   docker compose exec backend python manage.py primero_discover --out data/primero-config.md
   ```
   The report lists the module's case fields, every option list they use, the locations and the users the account may refer to. It also contains ready-to-paste mapping rows (`primero_id` and `expected_label` filled in) and a drift check of the current mapping. `data/` is not committed. Keep the report with the project records, not in this public repository.
4. Fill in `primero/config/lesotho.mapping.yaml` from the report and the approved code tables. Set `approved: true` only on approved rows, and give each service its recipient before setting `active: true`. Record the approval reference under `approval`, and raise `version`.
5. Run `docker compose exec backend python manage.py primero_check --all`. `drift` must be `ok`, and every listed warning should be understood.
6. Run `scripts/demo.sh`. It sends one synthetic referral, so confirm with the Primero administrators that a synthetic test case is acceptable. Check the case in Primero and record the result as evidence level 3.

### Changing the mapping

Code tables live in CSV worksheets under `primero/config/lesotho/` (`sex.csv`, `protection_concern.csv`), referenced from `lesotho.mapping.yaml`. Columns: `openchs_code,openchs_label,primero_id,expected_label,approved`. To fix or add a match:

1. Open the CSV (Excel is fine) and fill `primero_id` and `expected_label` (the label exactly as Primero shows it) on the row. Set `approved` to `yes` only when the Ministry has approved it. A blank `primero_id` means the code is known but unmapped, and referrals carrying it are held. Never guess a value.
   To list every OPENCHS code not yet in a table: `docker compose exec backend python manage.py primero_mapping worksheet protection_concern --out data/pc.csv --codes data/openchs-case-categories.json --level 2`, fill in the Primero column, then copy the file over the table's CSV.
2. Validate: `docker compose exec backend python manage.py primero_mapping check` (version, short hash, problems with `file:line`, and per-table approved / unapproved / unmapped counts; exit code 1 if invalid). `primero_mapping show sex` prints a table.
3. No restart is needed: the backend and the worker reload the mapping when a file changes. While the file is invalid the API answers 503 and sending pauses until it is fixed.
4. Re-run the referral. The drift check runs again by itself because the mapping hash changed. Raise `version` in the YAML when approved rows change.

Once connected, the worker re-runs the drift check every `PRIMERO_DRIFT_CHECK_MINUTES` (default 60), and shortly after the mapping file changes. If Primero's configuration stops matching the mapping (a field removed, an option relabelled, a recipient deactivated), sending pauses, a `config_drift` alert opens and the status page lists each finding. Sending resumes once a check passes. A check can be run on demand from the status page.

### Operations

- **Mapping page:** `/admin/primero/mapping/` (operators only) shows the active mapping file, version, hash and approval, every lookup row with its approved flag and the live label status from the last drift check, and the services with their recipients. It is read-only; changes are made in the files (see Changing the mapping).
- **Bulk recovery:** after an outage or a fix, preview with `--dry-run`, then run `primero_ops` (see Commands). Every action writes an audit event with a reason code.
- **Cancel:** an `unresolved` operation cannot be cancelled, because the case may already exist in Primero. Resolve it first (exists / does not exist).
- **Primero role cannot read cases:** set `PRIMERO_RECONCILE_MODE=assisted`. The worker then leaves `unresolved` operations for an operator to resolve in the admin.

## Tests

```bash
docker compose exec backend pytest -q
```

CI (`.github/workflows/gateway.yml`) runs the migration check, `manage.py check` and the tests on PostgreSQL for every change under `apps/gateway/`.

## Layout

```
apps/gateway/
├── gateway/            # Django project: settings, urls, wsgi, test_settings
├── primero/
│   ├── api/            # inbound API for OPENCHS: /api/primero/v1/            (#39, #40)
│   ├── client/         # Primero API v2 client, JWT token provider             (#37)
│   ├── mapping/        # versioned field and service mapping                   (#38)
│   ├── services/       # submission, status queries, manual actions            (#39, #40, #44)
│   ├── worker/         # queue worker, executors, retries, circuit breaker     (#41, #42)
│   ├── audit/          # metadata-only, hash-chained audit log                 (#43)
│   ├── mock_primero/   # fake Primero API v2 for development and tests         (#45)
│   ├── config/         # lesotho.mapping.yaml (business configuration, no secrets)
│   ├── management/commands/
│   └── tests/
├── docs/SYSTEM_DESIGN.md, docs/examples/   # design and synthetic request examples
├── scripts/demo.sh     # end-to-end demo against the mock
├── docker-compose.yml  Dockerfile  entrypoint.sh  .env.example
└── requirements/
```

Folders without code yet are created by the issue that needs them, following section 4.3 of the design.

## Current state

| Done | Next |
|---|---|
| Project, settings, Docker stack, CI | Re-referral update type (new referral on the existing case) (#40) |
| Data model and migration: referral, operation (queue), attempt, audit, state, outbox, outage, alert (section 5) | `GET /operations?changed_since` feed and status callback (#40, section 6.4) |
| Primero client: token provider, re-login on 401, TLS policy, error classification (#37) | |
| Mock Primero with fault scenarios: lost response, timeouts, 401/403/409/422/429/503, outages (#45) | Retention purge (`primero_purge`) and payload key rotation command (section 16.5) |
| Audit writer with hash chain, verifier, log redaction (#43) | Backlog drain rate after an outage; display-ID backfill job |
| Payload encryption with key rotation; deterministic case UUID; referral references | Lesotho mapping rows and recipients, once approved (#36, #38) |
| Client-key authentication, IP allow-list, error envelope, request IDs; `primero_client_key` command | Ministry decisions on unmapped OPENCHS codes (sex "Unknown"/"Hermaphrodites", information-inquiry categories) |
| Mapping: schema and semantic validation, transforms, engine, consent rules; Lesotho and mock mapping files (#38) | |
| Create Referral intake: `POST /referrals`, idempotency, `GET /operations/{id}`, `GET /referrals/{ref}`, `GET /services` (#39) | |
| Worker: claim with `SKIP LOCKED`, step machine, retries, lease sweeper, circuit breaker with probes (#41) | |
| Reconciliation of uncertain create and refer steps; 409 recognised by our reference (#42) | |
| Send Update: `POST /referrals/{ref}/updates` and `SendUpdateExecutor` (PATCH, reconciled by subform `unique_id` or values) (#40) | |
| Per-client rate limit in Redis, fail-open (section 8.1) | |
| Alert notifications (e-mail, signed webhook) and the alert evaluator: stale workers, stalled queue, aging and stuck operations, circuit escalation, callback backlog (#44, section 14.4) | |
| Operator admin, read-only: operations with attempts and audit trail, referrals, alerts, outages; status page with connection test; `primero_operator` command (#44) | |
| Operator actions with reason codes and audit: retry now, cancel, resolve uncertain, clear circuit (#44) | |
| Bulk operations (`primero_ops`: retry, revalidate, verify-since), assisted reconcile mode, read-only mapping page | |
| Drift check against Primero forms, lookups, locations and recipients; blocks sending on errors (section 8.4.5); `primero_discover` | |
| Plug-and-play mapping: CSV code tables, hot reload without restarts, `primero_mapping`; dry run `POST /referrals/validate`; `openchs_send_referral.py --check` mismatch summary | |
| Contract hardening: services aliases for the OPENCHS client (`version`, `name`), envelope for every error incl. unknown `/api/` paths, withdrawn consent stops Send Update | |

### Commands

| Command | Purpose |
|---|---|
| `python manage.py primero_client_key create <name> [--allowed-ip <ip>]` | Issue a key for a calling system (shown once). Also `rotate`, `revoke`, `list` |
| `python manage.py primero_check [--audit] [--drift] [--all]` | Readiness: database, worker, circuit, settings, mapping file; `--audit` verifies the audit chain; `--drift` logs in and compares the mapping with Primero's forms, lookups and recipients |
| `python manage.py primero_mapping check [--file P]` / `worksheet TABLE --out P [--codes J] [--level N]` / `show TABLE` | Validate the mapping, export a lookup table as a CSV to fill in, print a table (codes and labels only) |
| `python manage.py primero_discover [--out <file>]` | Describe a Primero instance's configuration with draft mapping rows (configuration only, never cases) |
| `python manage.py primero_worker` | Run the delivery worker (the `primero_worker` service) |
| `python manage.py primero_ops retry --status failed\|needs_action [--code C] [--since ISO] --reason R [--dry-run]` | Bulk re-queue with the same checks and audit as the admin action (reason codes: `primero_recovered`, `credentials_fixed`, `config_fixed`, `transient_cleared`, `other_documented`) |
| `python manage.py primero_ops revalidate --reason config_fixed [--code C] [--dry-run]` | After a mapping fix, re-check Needs Action operations. Only the referral recipient and service can be rebuilt; data problems must be fixed in OPENCHS and resubmitted |
| `python manage.py primero_ops verify-since <ISO datetime> [--dry-run]` | After an incident, confirm delivered cases and referrals still exist in Primero (read-only; reports mismatches) |
| `python manage.py primero_operator <username>` | Create a read-only admin operator (group `primero-operators`); prints a one-time password |

## Evidence levels

| Level | Meaning |
|---|---|
| 1 | Development (unit tests) |
| 2 | Simulated integration (mock Primero API) |
| 3 | Verified on the Lesotho CPIMS+ test environment. Only this level supports G4 |
