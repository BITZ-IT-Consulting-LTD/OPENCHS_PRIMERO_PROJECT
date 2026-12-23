# OPENCHS Child Helpline gateway

The D3 outbound gateway (contract item 70). It receives authorised referral operations from OPENCHS and delivers them to the Primero CPIMS+ API v2 of the Lesotho deployment. It calls Primero directly; there is no OpenFN or X-Road in the path.

The design is in [docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md), which starts with a reviewer overview (what the gateway does, its guarantees and where to find what). It is the reference for every issue in Epic D3 (#60).

## Documentation

| Document | For |
|---|---|
| [System design](docs/SYSTEM_DESIGN.md) and its [review record](docs/DESIGN_REVIEW.md) | How and why the gateway works; Primero's review |
| [API guide](docs/API_GUIDE.md) and [openapi.yaml](docs/openapi.yaml) | OPENCHS developers: every call with sample requests and responses; the machine-readable specification |
| [Field mapping](docs/FIELD_MAPPING.md) | Each OPENCHS field, its CPIMS+ field and its Ministry approval (generated from the mapping) |
| [Setup, configuration and support](docs/SETUP_AND_SUPPORT.md) | Installing, configuring and running the gateway; alerts and what to do |
| [Environments and versions](docs/ENVIRONMENTS.md) | Where the gateway runs and on what |
| [Known gaps](docs/KNOWN_GAPS.md) | Re-referral, record deletion, key rotation, and what waits on others |
| [Test evidence](docs/evidence/README.md) and [D3 test report](docs/evidence/D3_TEST_REPORT.md) | Scenario test data, the generated test report and the Lesotho results |
| [Security test report](docs/SECURITY_TEST_REPORT.md) | Security tests and their results |
| [Security controls](docs/GATEWAY_SECURITY_REVIEW.md) | Admin, approval and outbound connection controls |

## Gateway integrations runbook

See [Gateway integrations runbook](docs/GATEWAY_INTEGRATIONS_RUNBOOK.md) for onboarding sources and destinations, assigning admin roles, and verifying and rolling back routes in staging.

## Run it locally

Requirements: Docker with Compose v2.

Local development (DEBUG on, built-in Primero mock, synthetic mapping):

```bash
cd apps/gateway
cp .env.dev.example .env      # then set DB_PASSWORD, PRIMERO_PAYLOAD_KEYS and PRIMERO_UUID_NAMESPACE
docker compose up -d --build  # also reads docker-compose.override.yml: source mounted, dev tools, auto-reload
curl http://localhost:8000/api/primero/v1/health
```

`/health` answers only `{"status": ...}` to callers outside the internal network; the per-check detail goes to localhost, `PRIMERO_HEALTH_DETAIL_NETWORKS` and clients with a key. It reports not ready until a worker heartbeat is fresh.

A deployed gateway uses the secure defaults instead: `cp .env.example .env`, fill in the settings, supply each secret as a file (`NAME_FILE`, mounted by `docker-compose.prod.yml` from `deploy/secrets/`; see [setup](docs/SETUP_AND_SUPPORT.md) section 2.1), run `manage.py primero_readiness`, and run `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build` (the development override is skipped: pinned images, no source mount, `DEBUG=False`, mock off, nginx in front, and the daily `maintenance` job). In production `manage.py check` refuses to start with an unsafe setting (DEBUG or mock on, `http://` Primero URL, wildcard `ALLOWED_HOSTS`, missing secrets, insecure cookies). nginx (`deploy/nginx/gateway.conf`) terminates TLS and holds the allow-lists for the OPENCHS API, `/admin/`, `/health` and `/metrics`; replace the example addresses in `deploy/nginx/allow-*.inc`. Backups: `deploy/backup.sh` (encrypted `pg_dump`), `deploy/restore.sh`, and `scripts/restore_drill.sh` to rehearse a restore (design section 16.6). Database roles: `deploy/db_roles.sql` creates `gateway_migrate`, `gateway_app` and `gateway_maint`; set `DB_USER=gateway_app` and `DB_MIGRATE_USER=gateway_migrate` (migrations only), and run `primero_purge` as `gateway_maint`. The bundled `db` service is a single-owner development database.

| Service | Role |
|---|---|
| `db` | PostgreSQL 16 (queue, ledger, audit) |
| `backend` | Django API for OPENCHS and the operator admin (gunicorn, port 8000). Runs the migrations on start |
| `primero_worker` | Delivery worker (`manage.py primero_worker`) |
| `scheduler` | `manage.py primero_scheduler --loop`: alert evaluation outside the worker (a dead worker still raises an alert), the display-ID backfill, the case progress poll (off unless `PRIMERO_PROGRESS_ENABLED`) and the daily audit chain verification |
| `callbacks` | `manage.py primero_callbacks --loop`: signed status callbacks to OPENCHS, for clients that enable them (design section 6.4) |
| `redis` | Short-lived counters only (rate limits, login lockout). The queue, retries and outage state are in PostgreSQL (design section 3.1) |
| `nginx`, `maintenance` | Production only (`docker-compose.prod.yml`): TLS and allow-lists; daily `primero_purge` as the `gateway_maint` role |

With `PRIMERO_MOCK_ENABLED=True` (development only), a fake Primero API v2 is served at `/mock-primero/api/v2/`, and `.env.dev.example` points the gateway at it with the synthetic mapping `primero/config/mock.mapping.yaml`.

## Demo

With the stack running:

```bash
scripts/demo.sh                      # one synthetic referral: queued -> delivered, with the Primero case ID
scripts/demo.sh lost_after_commit    # Primero saves the case but the reply is lost: unresolved -> reconciled -> delivered, one case
scripts/demo.sh referral_refused     # case created, referral refused: needs_action (referral_refused)
scripts/demo.sh unprocessable        # Primero rejects a field: needs_action (validation)
```

In development the first request activates the configured mapping automatically (`PRIMERO_MAPPING_AUTO_ACTIVATE`, on outside production), so the demo needs no extra step. The script issues a client key, sets the mock scenario, posts `docs/examples/create_referral.json` to `POST /api/primero/v1/referrals`, polls `GET /operations/{id}` and verifies the audit chain. Other scenarios are listed in section 17.2 of the design.

## OPENCHS API and reference client

The inbound API lives under `/api/primero/v1/` (section 6 of the design): `GET /services`, `POST /referrals`, `POST /referrals/validate` (dry run), `POST /referrals/{ref}/updates`, `POST /referrals/{ref}/consent` (record a withdrawal or change of consent), `GET /referrals/{ref}`, `GET /operations/{id}`, `GET /operations?changed_since=<cursor>` (status feed), `GET /health`. A second referral for an OPENCHS case that already has one is refused with 409 `case_already_referred`. All errors share one envelope. `POST /referrals/validate` takes the same body as `POST /referrals`, needs no `Idempotency-Key` and answers 200 with `{"valid", "mapping_version", "sending_blocked", "issues": [{"path", "code"}]}`; nothing is stored or sent to Primero. `GET /services` returns both `mapping_version`/`version` and `label`/`name`. Status bodies carry `business_status` and `progress`: `not_confirmed` and `null` unless case progress from Primero is on (`PRIMERO_PROGRESS_ENABLED`, status only, off by default; design section 8.12), and every feed item has a `change` field (`status` or `progress`).

`scripts/openchs_send_referral.py` (standard library only) reads cases from OPENCHS and sends or checks them. It needs `OPENCHS_URL`, `OPENCHS_USER`, `OPENCHS_PASSWORD`, `GATEWAY_URL` and `GATEWAY_KEY` in the environment.

```bash
scripts/openchs_send_referral.py --services                                   # list service codes
scripts/openchs_send_referral.py <case-id> --service child_protection_service     # send one case
# check many cases against the active mapping; nothing is sent to Primero
scripts/openchs_send_referral.py <case-id> <case-id> --ids-file ids.txt --service child_protection_service --check
```

`--check` prints one line per case (`valid`, or `path:code` list) and ends with a MISMATCH SUMMARY grouped by path and code. For the code fields (`case.cat_id_1`, `case.clients[0].contact_sex_id`, `case.clients[0].contact_location_id_2`) it also lists the offending OPENCHS code values with counts, which is the list of mapping rows to add. It never prints names, narratives or phone numbers.

To follow the same referrals in the browser, create an operator login and open the admin:

```bash
docker compose exec backend python manage.py primero_operator demo.operator   # prints a one-time password
```

- http://localhost:8000/admin/primero/status/ : readiness, mapping version, queue counts, workers, open alerts, settings (secrets shown only as set / not set / invalid) and a **Test connection** button.
- http://localhost:8000/admin/primero/operation/ : every operation with its status, step and error class. Open one to see each call to Primero and the audit trail. No payload or case content is shown.
- http://localhost:8000/admin/primero/referral/ : OPENCHS referral ↔ Primero case ID, linkage state.

## Connecting to a real Primero environment

No code changes are needed: connecting is configuration plus an approved mapping.

**What we need first**

| Item | From |
|---|---|
| Base URL of the Primero API (`https://<host>/api/v2`) and, if it uses a private CA, the CA bundle | Primero administrators |
| The authentication mode (native or identity provider) and whether CSRF protection is on, and a dedicated integration account with the least-privilege role in design section 13 (create cases, write approved forms, refer, read own records; no export) | Primero administrators |
| Agreed target fields for the narrative and the ABR ID, the approved code tables (sex, protection concerns, locations) and the service list with a recipient user per service | Ministry and Primero administrators (#36, #38) |
| The gateway's outbound IP allowed by Primero, if they filter | Primero hosting |

**Steps**

1. In `.env`, set `PRIMERO_BASE_URL`, `PRIMERO_AUTH_MODE` (`basic`, `session` or `idp`, design section 7.1), `PRIMERO_USERNAME`, `PRIMERO_PASSWORD` (or the `PRIMERO_IDP_*` settings), and `PRIMERO_CA_BUNDLE` if needed, set `PRIMERO_MOCK_ENABLED=False` and `PRIMERO_MAPPING_FILE=primero/config/lesotho.mapping.yaml`. Apply with `docker compose up -d --force-recreate backend primero_worker`.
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

Code tables live in CSV worksheets under `primero/config/lesotho/` (`sex.csv`, `protection_concern.csv`, `location.csv`), referenced from `lesotho.mapping.yaml`. Columns: `openchs_code,openchs_label,primero_id,expected_label,approved`. To fix or add a match:

1. Open the CSV (Excel is fine) and fill `primero_id` and `expected_label` (the label exactly as Primero shows it) on the row. Set `approved` to `yes` only when the Ministry has approved it. A blank `primero_id` means the code is known but unmapped, and referrals carrying it are held. Never guess a value.
   To list every OPENCHS code not yet in a table: `docker compose exec backend python manage.py primero_mapping worksheet protection_concern --out data/pc.csv --codes data/openchs-case-categories.json --level 2`, fill in the Primero column, then copy the file over the table's CSV.
2. Validate: `docker compose exec backend python manage.py primero_mapping check` (version, short hash, whether it differs from the active mapping, problems with `file:line`, and per-table counts; exit code 1 if invalid). `primero_mapping show sex` prints a table. Optional provenance columns after `approved`: `approved_by`, `approved_on` (YYYY-MM-DD), `ministry_ref`, `note`.
3. **Activate.** Editing a file changes nothing on a running gateway. `primero_mapping activate --by <you> [--approved-by <second person>]` validates the file, stores an immutable snapshot, makes it active for the web and the worker together and audits it (counts of rows added, removed, changed). An invalid file is refused and never affects the running gateway. `primero_mapping history` lists activations; `primero_mapping rollback [--to HASH]` goes back.
   In production (`PRIMERO_ENVIRONMENT=production`) activation is refused unless the `approval` block is complete, every approved row has `approved_by` and `approved_on`, and `--approved-by` is a different person from `--by`. In development and tests the configured file is activated automatically when nothing is active.
4. Re-run the referral. The drift check runs again by itself because the mapping hash changed. Raise `version` in the YAML when approved rows change.

Once connected, the worker re-runs the drift check every `PRIMERO_DRIFT_CHECK_MINUTES` (default 60), and shortly after the mapping file changes. If Primero's configuration stops matching the mapping (a field removed, an option relabelled, a recipient deactivated), the operations that would use the changed item are held as `needs_action: mapping_drift`, a `config_drift` alert opens and the status page lists each finding. Everything else keeps flowing; only a global finding (login, module or forms unreadable) pauses all sending. Held operations are queued again by the first check that no longer reports their finding. A check can be run on demand from the status page.

### Operations

- **Mapping page:** `/admin/primero/mapping/` (operators only) shows the active mapping file, version, hash and approval, every lookup row with its approved flag and the live label status from the last drift check, and the services with their recipients. It is read-only; changes are made in the files and then activated (see Changing the mapping).
- **Bulk recovery:** after an outage or a fix, preview with `--dry-run`, then run `primero_ops` (see Commands). Every action writes an audit event with a reason code.
- **Cancel:** an `unresolved` operation cannot be cancelled, because the case may already exist in Primero. Resolve it first (exists / does not exist).
- **Primero role cannot read cases:** set `PRIMERO_RECONCILE_MODE=assisted`. The worker then leaves `unresolved` operations for an operator to resolve in the admin.

## Tests

```bash
docker compose exec backend pytest -q
```

CI (`.github/workflows/gateway.yml`) runs ruff, the migration check, `manage.py check`, the tests on PostgreSQL with a branch-coverage floor, and `pip-audit` on the pinned dependencies, for every change under `apps/gateway/`. Dependabot proposes dependency and image updates.

## Layout

```
apps/gateway/
├── gateway/            # Django project: settings, urls, wsgi, test_settings
├── primero/
│   ├── api/            # inbound API for OPENCHS: /api/primero/v1/              (#39, #40)
│   ├── client/         # Primero API v2 client: Basic, session or IdP auth     (#37)
│   ├── mapping/        # versioned mapping, code tables, drift check           (#38)
│   ├── services/       # submission, consent, status queries, operator actions (#39, #40, #44)
│   ├── worker/         # queue, executors, retries, circuit, drain, recovery   (#41, #42)
│   ├── audit/          # metadata-only, hash-chained audit log                 (#43)
│   ├── callbacks/      # signed status callbacks to OPENCHS (section 6.4)
│   ├── crypto/         # payload encryption, key checks and fingerprints
│   ├── observability/  # JSON logging and Prometheus metrics (section 14)
│   ├── mock_primero/   # fake Primero API v2 for development and tests         (#45)
│   ├── config/         # mapping files and CSV code tables (no secrets)
│   ├── management/commands/
│   └── tests/
├── deploy/             # nginx, database roles, backup, restore, maintenance
├── docs/SYSTEM_DESIGN.md, docs/examples/   # design and synthetic request examples
├── scripts/            # demo, restore drill, OPENCHS reference client, key fingerprint
├── docker-compose.yml  docker-compose.prod.yml  Dockerfile  entrypoint.sh  .env.example
└── requirements/
```

The full module tree is in section 4.3 of the design. What this version covers, and what waits on decisions from Primero, the Ministry and the OPENCHS team, is in sections 1.2 and 18.

## Commands

| Command | Purpose |
|---|---|
| `python manage.py primero_client_key create <name> [--allowed-ip <ip>]` | Issue a key for a calling system (shown once). Also `rotate`, `revoke`, `list` |
| `python manage.py primero_check [--audit] [--drift] [--all]` | Readiness: database, worker, circuit, settings, mapping file; `--audit` verifies the audit chain; `--drift` logs in and compares the mapping with Primero's forms, lookups and recipients |
| `python manage.py primero_readiness [--json]` | Read-only pre-go-live check: OK or FAIL for the database, settings, payload keys, mapping, Primero login, drift, client key and permission groups; exit 1 on any FAIL (design section 14.6) |
| `python manage.py primero_watchdog [--failures N] [--state-file F]` | Alert when the gateway is down. Run every minute from cron on another machine, with `PRIMERO_WATCHDOG_HEALTH_URL` set (design section 14.5) |
| `python manage.py primero_mapping check [--file P]` / `activate [--file P] --by U [--approved-by U2]` / `rollback [--to HASH]` / `history` / `worksheet TABLE --out P [--codes J] [--level N]` / `show TABLE [--active]` | Validate, activate and roll back the mapping; export a lookup table as a CSV to fill in; print a table (codes and labels only) |
| `python manage.py primero_scheduler [--loop]` | The `scheduler` service: alert evaluation (opens `worker_absent` when no worker is alive), the display-ID backfill, the case progress poll and the daily audit chain verification (`audit_chain_broken`). `primero_alerts` runs the alert rules alone |
| `python manage.py primero_backfill_display_ids [--batch N] [--dry-run]` | Fill in missing Primero case display IDs (reads `case_id_display` only, never overwrites) |
| `python manage.py primero_progress [--batch N] [--dry-run]` | Read the referral and case status of delivered referrals from Primero (statuses only; the scheduler runs it when `PRIMERO_PROGRESS_ENABLED` is on) |
| `python manage.py primero_callbacks [--loop]` | Send queued status callbacks (the `callbacks` service) |
| `python manage.py primero_callback_config enable\|rotate\|disable\|show\|reencrypt` | Turn a client's status callback on or off and manage its signing secret (printed once; audited) |
| `python manage.py primero_keys fingerprint\|verify FILE` | Print or check non-reversible fingerprints of the payload keys and UUID namespace, for key escrow (design section 16.6) |
| `python manage.py primero_purge [--retention-days N] [--undelivered-payload-days N] [--dry-run]` | Retention: purge terminal metadata and old audit events (checkpointed, chain stays verifiable). Run as the `gateway_maint` role |
| `python manage.py primero_rotate_keys [--dry-run]` | Re-encrypt held payloads and client callback secrets with the current key (add the new key first, restart, run, then remove the old key) |
| `python manage.py primero_discover [--out <file>]` | Describe a Primero instance's configuration with draft mapping rows (configuration only, never cases) |
| `python manage.py primero_worker` | Run the delivery worker (the `primero_worker` service) |
| `python manage.py primero_ops retry --status failed\|needs_action [--code C] [--since ISO] --reason R [--dry-run]` | Bulk re-queue with the same checks and audit as the admin action (reason codes: `primero_recovered`, `credentials_fixed`, `config_fixed`, `transient_cleared`, `other_documented`) |
| `python manage.py primero_ops revalidate --reason config_fixed [--code C] [--dry-run]` | After a mapping fix, re-check Needs Action operations. Only the referral recipient and service can be rebuilt; data problems must be fixed in OPENCHS and resubmitted |
| `python manage.py primero_ops verify-since <ISO datetime> [--dry-run]` | After an incident, confirm delivered cases and referrals still exist in Primero (read-only; reports mismatches) |
| `python manage.py primero_operator <username> [--viewer] [--by U]` | Create an admin user (`primero-operators`: view and act; `--viewer`: group `primero-viewers`, view only); prints a one-time password. Operator commands audit the OS user or `--by`, never a fixed name |

## Evidence levels

| Level | Meaning |
|---|---|
| 1 | Development (unit tests) |
| 2 | Simulated integration (mock Primero API) |
| 3 | Verified on the Lesotho CPIMS+ test environment. Only this level supports G4 |
