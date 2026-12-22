# Setup, configuration and support guide

For the people who install, configure and look after the gateway. It brings the procedures together in
the order they are needed and points to the detail: the [README](../README.md) for commands, the
[design](SYSTEM_DESIGN.md) for why things work as they do, and the
[integrations runbook](GATEWAY_INTEGRATIONS_RUNBOOK.md) for extra sources and destinations.

Run every `manage.py` command inside the backend container:
`docker compose exec backend python manage.py <command>`.

## 1. Install

### 1.1 Developer workstation (mock Primero)

```bash
cd apps/gateway
cp .env.dev.example .env        # set DB_PASSWORD, PRIMERO_PAYLOAD_KEYS and PRIMERO_UUID_NAMESPACE
docker compose up -d --build
curl http://localhost:8000/api/primero/v1/health
scripts/demo.sh                 # one synthetic referral: queued -> delivered
```

The mock Primero answers at `/mock-primero/api/v2`, and the synthetic mapping
`primero/config/mock.mapping.yaml` is activated automatically.

### 1.2 Deployed gateway (test, UAT, production)

1. Create the database roles with `deploy/db_roles.sql` (`gateway_migrate`, `gateway_app`, `gateway_maint`).
2. `cp .env.example .env` and fill in every value from the environment's secret store (section 2). The
   file is never committed.
3. Put the TLS certificate (`fullchain.pem`, `privkey.pem`) in `TLS_DIR`. Replace the example addresses
   in `deploy/nginx/allow-*.inc` with the real OPENCHS, operator and monitoring addresses.
4. Start: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build`. The backend
   runs the migrations as `gateway_migrate` on start.
5. `manage.py check --deploy` and `manage.py primero_check`. In production the gateway refuses to start
   with an unsafe setting: debug or mock on, a plain `http://` Primero address, wildcard hosts, a missing
   or placeholder secret, or insecure cookies.
6. Create the operator logins: `primero_operator <username> [--viewer]`. It prints a one-time password.
7. Issue the OPENCHS client key: `primero_client_key create openchs [--allowed-ip <address>]`. It is
   shown once; hand it over through the secret store, never by email or chat.
8. Connect to Primero and activate the approved mapping (section 3).
9. Schedule `deploy/backup.sh` and rehearse a restore with `scripts/restore_drill.sh` (design section 16.6).

## 2. Configuration

There are three tiers (design section 12):

| Tier | What | Where | Change |
|---|---|---|---|
| Secrets | Primero password or identity-provider secret, payload keys, Django secret key, database passwords, alert webhook secret | Secret store, then `.env` on the host | Rotation procedures (section 6) |
| Deployment settings | Primero URL, timeouts, worker sizing, retention, alert recipients, feature switches | `.env` | Restart the affected service |
| Business configuration | Field rules, code tables, services and recipients, retry schedule | `primero/config/lesotho.mapping.yaml` and its CSV worksheets, in Git | Pull request, Ministry approval, then `primero_mapping activate` |

Values to generate for a new environment (never reuse them across environments):

```bash
python -c "import secrets; print(secrets.token_urlsafe(50))"                                  # SECRET_KEY
python -c "from cryptography.fernet import Fernet; print('1:' + Fernet.generate_key().decode())"  # PRIMERO_PAYLOAD_KEYS
python -c "import uuid; print(uuid.uuid4())"                                                  # PRIMERO_UUID_NAMESPACE
```

`PRIMERO_UUID_NAMESPACE` is fixed for the life of the environment: it derives the Primero case IDs,
and changing it would let a resubmission create a second case. Escrow it with the payload keys
(`primero_keys fingerprint` gives values to check the escrow copy against).

Every variable, its default and whether it is required is listed in design section 12.2. The status
page (`/admin/primero/status/`) shows the live values, with secrets shown only as set or not set.

## 3. Connect to Primero and activate the mapping

The steps are in the README, under "Connecting to a real Primero environment":
1. Set the Primero URL, authentication mode and account.
2. **Test connection** on the status page.
3. Run `primero_discover` to describe the instance.
4. Fill in and approve the mapping.
5. Run `primero_check --all`.
6. Send one agreed synthetic referral.

The mapping in force is always the *activated* one, not the file on disk:

```bash
python manage.py primero_mapping check                       # validate the file; exit 1 if invalid
python manage.py primero_mapping activate --by <you> --approved-by <second person>
python manage.py primero_mapping history                     # what was active when
python manage.py primero_mapping rollback [--to HASH]        # go back
```

In production, activation needs:
- a complete `approval` block in the file;
- `approved_by` and `approved_on` on every approved row;
- a second person, different from the first, passed as `--approved-by`.

Regenerate [FIELD_MAPPING.md](FIELD_MAPPING.md) with `python scripts/field_mapping_report.py` after any
mapping change, and commit it with the change.

## 4. Daily checks

| Check | Where | Healthy |
|---|---|---|
| Readiness | `GET /api/primero/v1/health` or the status page | `ok`: database, mapping, secrets and a fresh worker heartbeat |
| Open alerts | Status page, and the alert channel | None, or each one owned |
| Needs Action | `/admin/primero/operation/?status=needs_action` | Empty, or each one being worked |
| Oldest undelivered operation | Status page queue counts | Minutes, not hours |
| Audit chain | Verified daily by the scheduler; on demand with `primero_check --audit` | `ok` |
| Backups | Backup log and the off-site copy | Last night's file present |

## 5. Alerts and what to do

No alert contains case content: only counts, identifiers and codes (design section 14.4).

| Alert | Likely cause | Action |
|---|---|---|
| `worker_down` | The worker container stopped or hangs | `docker compose ps`; restart `primero_worker`; check its logs. Nothing is lost: leases expire and another worker picks the items up |
| `circuit_open` (then `:4h`, `:24h`) | Primero unreachable or failing | Check Primero with its administrators. Delivery resumes by itself when Primero answers; the backlog drains at a limited rate (`backlog_draining`). Afterwards run `primero_ops verify-since <outage start>` |
| `auth_failure` | Primero refused the integration account: password changed, account locked or disabled | Fix the account with Primero, update the secret, restart `backend` and `primero_worker`. Sending is paused meanwhile so the account is not locked by repeated failures |
| `queue_stalled` | Items due but not moving while Primero is up | Check the worker logs and the drift status (a drift finding holds affected items) |
| `unresolved_stuck` | A reply was lost and the gateway cannot yet tell whether Primero saved the case | Usually clears by itself. If it persists, check the case in Primero by its helpline reference, then resolve in the admin as *exists* or *does not exist*. Never resend by hand |
| `needs_action_backlog` | Items waiting for a person | Work through section 5.1 |
| `operation_failed` | Retries used up on a temporary failure | Fix the cause, then **Retry** in the admin or `primero_ops retry --status failed --reason primero_recovered` |
| `config_drift` | Primero's configuration changed: a field removed, an option relabelled, a recipient disabled | Read the findings on the status page. Fix Primero or the mapping; held items are queued again by the next clean drift check |
| `undelivered_aging` | Something has been undelivered for days | Find it in the admin by age and follow its status |
| `callback_backlog`, `callback_failed` | OPENCHS's callback receiver is unreachable or refusing | Tell the OPENCHS team; the status feed still works |
| `audit_chain_broken` | The audit log was altered or a purge was interrupted | Treat as a security incident: preserve the database, inform the project lead, run `primero_check --audit` for the first broken position |

### 5.1 Needs Action codes

The fix for each code is in design section 10.3. In short:

| Code | Who fixes it |
|---|---|
| `validation_<field>`, `unmapped_value` (a value in the data) | The helpline corrects the case in OPENCHS and resubmits |
| `unmapped_value` (a missing row), `config_missing_target`, `referral_refused` (recipient) | Mapping owner: add or fix the row or recipient, have it approved, activate, then `primero_ops revalidate --reason config_fixed` |
| `forbidden`, `fields_not_saved` | Primero administrators: the integration role's permissions. Then Retry |
| `uuid_conflict`, `not_found`, `reconcile_ambiguous`, `poison_operation` | Gateway support, with Primero: investigate, then resolve in the admin |
| `payload_unreadable` | Gateway support: restore the missing payload key, or ask OPENCHS to resubmit |
| `mapping_drift` | Clears by itself after the Primero or mapping fix (see `config_drift`) |

Every operator action asks for a reason code and is written to the audit log. An `unresolved` item
cannot be cancelled until it is resolved, because the case may already exist in Primero.

## 6. Routine procedures

| Procedure | How |
|---|---|
| Release | Design section 16.4: build, `primero_mapping check`, deploy `backend` (migrations), deploy `primero_worker`, `primero_check --all`, synthetic smoke test outside production. Roll back by redeploying the previous image |
| Rotate a secret | [KNOWN_GAPS.md](KNOWN_GAPS.md) section 3 lists each secret, its procedure and its limits |
| Bulk recovery after an outage or fix | `primero_ops retry ... --dry-run` first, then without `--dry-run` |
| After an outage or a restore of either side | `primero_ops verify-since <ISO time>`: read-only, reports cases or referrals missing in Primero |
| Retention | Daily `primero_purge` as `gateway_maint` (the `maintenance` service). `--dry-run` shows what it would delete |
| Backup and restore | `deploy/backup.sh`, `deploy/restore.sh`, and a drill with `scripts/restore_drill.sh` |

## 7. Logs and privacy

Logs are JSON lines with a `request_id`. They hold identifiers, statuses and error codes, never case
content: names, narratives, phone numbers and ABR IDs are kept out of logs, alerts, the audit log and
the admin pages. Scenario SEC-05 tests this. When raising a ticket, quote the `request_id`,
`operation_id` or `referral_ref`, never details about the child.

## 8. Support model

| Level | Who | Handles |
|---|---|---|
| 1 | Helpline supervisors (OPENCHS) | Agent questions; Needs Action items that need a correction in OPENCHS |
| 2 | Gateway operators (`primero-operators` group) | Alerts, retries, resolving unresolved items, mapping activation with a second operator |
| 3 | BITZ gateway developers | Defects, releases, incidents, audit-chain alerts |
| Primero side | Primero administrators | Integration account, roles and permissions, recipients, instance outages |
| Business rules | Ministry | Code-table and field approvals, service recipients, consent and re-referral rules |

Names and contact details for each level are kept in the project's private contact list, not in this
public repository.
