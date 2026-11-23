# OPENCHS Child Helpline Gateway: Lesotho Primero CPIMS+ Integration

## System Design Document

| | |
|---|---|
| System | OPENCHS Child Helpline gateway, Lesotho Primero deployment |
| Code | `apps/gateway/` in this repository: Django project `gateway`, app `primero` |
| New module | `primero`: outbound integration from OPENCHS Child Helpline to Lesotho Primero CPIMS+ |
| Direction | Outbound: OPENCHS Child Helpline → Lesotho Primero CPIMS+ (API v2) |
| Stack | Python 3.12, Django 5.2, Django REST Framework 3.16, PostgreSQL, gunicorn, nginx, Docker Compose |
| Document type | System Design Document |
| Status | Draft for engineering review |

---

## Contents

1. [Introduction](#1-introduction)
2. [System context](#2-system-context)
3. [Key design decisions](#3-key-design-decisions)
4. [Architecture](#4-architecture)
5. [Data design](#5-data-design)
6. [Interface design: inbound API](#6-interface-design-inbound-api)
7. [Interface design: Primero client](#7-interface-design-primero-client)
8. [Component design](#8-component-design)
9. [Processing design: flows, states, transactions](#9-processing-design-flows-states-transactions)
10. [Error handling, retries and outage recovery](#10-error-handling-retries-and-outage-recovery)
11. [Concurrency and consistency](#11-concurrency-and-consistency)
12. [Configuration specification](#12-configuration-specification)
13. [Security design](#13-security-design)
14. [Observability](#14-observability)
15. [Performance and capacity](#15-performance-and-capacity)
16. [Deployment design](#16-deployment-design)
17. [Test design](#17-test-design)
18. [Assumptions and items to verify on the Lesotho API](#18-assumptions-and-items-to-verify-on-the-lesotho-api)

**Appendices**
- [A. Example payloads](#appendix-a-example-payloads)
- [B. Mapping file example](#appendix-b-mapping-file-example)
- [C. Key SQL](#appendix-c-key-sql)
- [D. Module reference by backlog issue](#appendix-d-module-reference-by-backlog-issue)
- [E. Glossary](#appendix-e-glossary)

---

## 1. Introduction

### 1.1 Purpose

This document describes the design of the `primero` module of the OPENCHS Child Helpline gateway. Once a helpline agent confirms a referral, the module:

- delivers it to the Lesotho Ministry's Primero CPIMS+ as a new case referred to the right service;
- delivers later follow-up information to that same case;
- does both exactly once, with nothing lost, nothing invented and nothing sensitive in logs.

"Gateway" here means the link that carries and guarantees communication between the OPENCHS helpline platform and Primero CPIMS+. It is a **store-and-forward integration service**, not an HTTP API gateway (such as Kong or an nginx proxy) that passes requests straight through. It accepts a referral, keeps it safely until Primero has confirmed it (minutes, or days during an outage), proves what happened, and never creates the same child's case twice. That is why it holds durable state (§3.1).

### 1.2 Scope

**In scope:**
- inbound API for OPENCHS;
- validation and mapping;
- persistent queue and worker;
- Primero API v2 client (authentication, create case, refer, update, lookup);
- idempotency and reconciliation;
- audit trail;
- admin and monitoring;
- configuration;
- deployment;
- tests and mock Primero;

**Out of scope for this delivery:**
- receiving status or intervention updates *from* Primero;
- transferring attachments or recordings;
- transferring the case plan;
- routing to non-Ministry providers;
- identity-registry (ABR) verification.

Section 8.12 notes how inbound updates would be added later without rework.

### 1.3 Audience

Backend developers building and maintaining the module, the Primero technical lead reviewing the interface, and the people who will operate the gateway.

### 1.4 Design constraints

| Constraint | Consequence |
|---|---|
| Same stack and operating model as the existing OPENCHS Child Helpline gateway (`openchscfc`) | Base settings, Docker image, entrypoint and Compose conventions are taken from it; the Primero code is its own project, so no other client is affected |
| Primero API v2 with JWT bearer tokens (60-minute lifetime) | Token provider with proactive renewal |
| Primero addresses referrals to a **user** | Service → recipient routing table in configuration |
| Child-protection data | Minimum fields only; encrypted at rest while queued; deleted after delivery; never logged |
| Either system can be unreachable for hours or days | Durable queue, per-operation retries plus a circuit breaker that pauses delivery during outages without consuming retries; undelivered work is never discarded automatically; the agent is never blocked (§10.4–10.8) |
| A duplicate case in CPIMS+ is a critical defect | Client-generated case UUID, idempotency keys and reconciliation |
| Field names and code lists change without a software release | Versioned mapping file, validated at startup |

---

## 2. System context

```mermaid
flowchart LR
    AG["Helpline agent"] --> OC["OPENCHS<br/>Child Helpline"]
    OC -- "HTTPS · client key<br/>Create Referral / Send Update" --> GW["OPENCHS Child Helpline gateway<br/>module: primero"]
    GW -- "HTTPS · JWT<br/>Primero API v2" --> PR["Lesotho Primero CPIMS+"]
    PR --- MIN["Ministry users:<br/>accept / reject, assign, manage"]
    OC -. "poll technical status<br/>(optional signed callback)" .- GW
    OPS["Gateway operators"] --> ADM["Gateway admin<br/>(metadata only)"]
    ADM --- GW
```

| Actor / system | Interaction with the module |
|---|---|
| OPENCHS Child Helpline | Calls the inbound API to create referrals and send updates; reads technical status |
| Lesotho Primero CPIMS+ | Receives case creation, referral and updates through API v2; answers lookups used for reconciliation and configuration checks |
| Gateway operators | Watch queue health, receive alerts, perform controlled manual actions |
| Ministry users | Work on the referred case inside CPIMS+ (outside this system) |

---

## 3. Key design decisions

| # | Decision | Alternatives considered | Rationale |
|---|---|---|---|
| DD-01 | Dedicated Django project (`apps/gateway`, app `primero`) built on the existing gateway's stack and conventions | New app inside `openchscfc/cfcbe`; code inside OPENCHS | Same proven stack and operating model, without coupling the Lesotho deployment's releases, dependencies or database to the other clients served by `openchscfc` |
| DD-02 | Asynchronous processing: the API stores the operation and returns **202**; a worker delivers it | Synchronous call to Primero inside the request | Primero downtime must not block or fail the agent. Retries over hours need a durable queue |
| DD-03 | **PostgreSQL as the queue, retry schedule and outage state** (`SELECT … FOR UPDATE SKIP LOCKED`); no message broker | Celery + Redis, RQ, Kafka | Accepting a referral and queuing it happen in one transaction, so neither can exist without the other. Delays are stored timestamps, not tasks held by a broker. One fewer system to run in Lesotho. Details in §3.1 |
| DD-04 | **Map at intake, store the mapped Primero payload** (encrypted), never the raw helpline payload | Store raw and map in the worker | Only approved fields are ever stored. Validation errors return to the agent immediately. The worker is deterministic. The mapping version is fixed per operation |
| DD-05 | Gateway derives the **Primero case UUID deterministically before the first attempt** (UUIDv5 of the client name and the OPENCHS referral ID) and sends it as `data.id` | Let Primero assign the ID; random UUID | A repeated create cannot make a second case (409 instead), so lost responses are safe to resolve. Because the UUID is derived, it stays the same even if the referral has to be resubmitted after a gateway database restore |
| DD-13 | **An accepted referral is never discarded automatically.** Outages pause delivery instead of consuming retries; undelivered work is kept (encrypted) until it is delivered or an operator cancels it | Fixed retry count, then drop | Either system will be unavailable at times; a referral about a child must survive any outage on either side |
| DD-06 | Three idempotency layers: client `Idempotency-Key`, case UUID, subform `unique_id` | Payload hashing | Deterministic keys beat heuristics. Each layer protects one hop |
| DD-07 | **Uncertain outcomes go to reconciliation, never to blind retry** | Retry everything | A timeout after sending may mean the case exists. We must check before resending |
| DD-08 | Explicit, reviewed code tables in a **versioned YAML mapping file**; no name or fuzzy matching | Fetch lookups and match labels | The Lesotho lookups reuse stock IDs with rewritten labels (§8.4.4), so name matching would put wrong concerns on cases |
| DD-09 | Secrets in environment / secret store only; **no web UI that edits `.env`**; read-only configuration status page instead | Admin UI to edit settings | Keeps credentials out of the web tier. Settings changes need a restart anyway. Mapping changes need review, not a form (§12.4) |
| DD-10 | Hash-chained, append-only audit table, with database grants preventing update/delete | Plain log files | Tamper evidence and queryability, with no sensitive content |
| DD-11 | Status to OPENCHS by **polling** `GET /operations/{id}`, plus an **optional signed callback** | Callback only | Polling works with any OPENCHS deployment; the callback is an improvement when OPENCHS can receive it |
| DD-12 | Referral (not transfer) in Primero, so the integration account keeps write access for Send Update | Transfer | Send Update needs write access to the case after acceptance. Must be confirmed with Primero (T-09, §18) |
| DD-14 | **Redis only as a cache for short-lived counters** (per-client rate limit); never for the queue or case data. If it is unreachable, requests are allowed | No shared cache; Redis as queue too | Several API processes must share one rate-limit counter per client. Nothing in Redis needs to survive a restart, so it runs without persistence. Refusing referrals because a rate counter is unavailable would be the wrong trade-off |

### 3.1 Why PostgreSQL holds the queue, and where a cache fits

The gateway needs durable storage regardless of how the queue is built: the permanent link between each OPENCHS referral and its Primero case (used by later updates and reconciliation), the idempotency records, the client keys and the audit trail. The question is only whether retries and delays should be handed to a broker (Celery with Redis, or Kafka) as well.

| Concern | With Celery + Redis | With the PostgreSQL queue (chosen) |
|---|---|---|
| Saving a referral and queuing its delivery | Two separate writes (database, then broker). A crash between them leaves a saved referral that is never sent, or a task without a referral, unless an outbox table is added, which brings back a database queue | One transaction: both happen or neither does |
| Retry delays | Delayed tasks wait in worker memory or a Redis sorted set. With the Redis broker, a delay longer than the visibility timeout can deliver the task twice: here, a **second case for the same child** | A `next_attempt_at` timestamp per operation, compared with the database clock |
| Primero unavailable for days | Retries are used up and referrals end as failed, unless custom pause logic is written around the broker | The circuit breaker pauses claiming; no retries are used, nothing is marked failed, sending resumes by itself (§10.4) |
| Status for OPENCHS and operators | Task state in the broker is temporary, so it is copied to the database anyway | The operation row is the status |
| Ordering per referral | Needs extra locking across tasks | One query condition (§11.3) |
| Operations in Lesotho | Two more services to deploy, secure, monitor and back up | No extra service for the queue |
| Throughput | Very high | Thousands of claims per second with `SKIP LOCKED`; expected load is tens of referrals a day (§15) |

Kafka is built for high-volume event streams read by many consumers. Neither applies here.

What is cached, and where:

| Item | Where | Why not Redis |
|---|---|---|
| Primero access token | Memory of each worker process; renewed before expiry (§8.8) | One token per process is what Primero expects; sharing it adds a secret to another store |
| Mapping file, service list | Memory, loaded once at start (§8.3) | Changes only on redeploy |
| Status queries | Not cached: one row read by primary key | Already sub-millisecond; a cache could show an outdated status |
| Per-client rate-limit counters | **Redis** (DD-14) | Must be shared by all API processes |
| Case content | Never cached anywhere | Child data; every extra copy is a leak risk |

If volume ever grows beyond what one database comfortably serves, the worker can move to a broker without changing the inbound API, the data model or the audit trail. The intake transaction would then write an outbox row that a relay publishes.

---

## 4. Architecture

### 4.1 Runtime view

```mermaid
flowchart TB
    subgraph host["Lesotho gateway deployment"]
        NG["nginx<br/>TLS · IP allow-list · body limit"]
        WEB["backend (gunicorn)<br/>Django · primero API + admin"]
        WRK["primero_worker<br/>(same image, management command)"]
        DB[("PostgreSQL<br/>ledger · queue · audit")]
        RD[("Redis<br/>rate-limit counters only")]
    end
    OC["OPENCHS"] --> NG --> WEB
    WEB --> DB
    WEB -.-> RD
    WRK --> DB
    WRK --> PR["Primero CPIMS+ API v2"]
    WEB -. "config status: test login only" .-> PR
    WRK -. "alerts" .-> AL["Email / chat webhook"]
    WRK -. "optional callback" .-> OC
```

| Process | Responsibility | Scaling |
|---|---|---|
| `backend` | Authenticate OPENCHS, validate, map, persist operations, answer status queries, serve admin | Stateless; normal gunicorn workers |
| `primero_worker` | Claim due operations, call Primero, record outcomes, reconcile, run periodic jobs (sweeper, alerts, purge, heartbeat) | One or more replicas; safe to run in parallel (§11) |
| `db` | Single source of truth for queue, ledger, audit and state | Backups, encrypted storage |
| `redis` | Per-client rate-limit counters for the API (DD-14). No persistence, no case data | Single instance; losing it only resets counters |
| `nginx` | TLS termination, IP allow-list for `/api/primero/`, admin protection, request size limits | n/a |

The web process **never** calls Primero for referrals. Only the worker does. The single exception is the operator-initiated "Test Primero connection" on the status page.

### 4.2 Logical layers

```mermaid
flowchart TB
    L1["Interface layer<br/>api/ (DRF views, serializers, auth) · admin.py · management commands"]
    L2["Application services<br/>services/ (submit, query, manual actions) · worker/ (executors, scheduler)"]
    L3["Domain<br/>models.py (ledger, enums, state rules) · mapping/ (engine, rules)"]
    L4["Infrastructure<br/>client/ (Primero HTTP) · crypto/ · audit/ · alerts/ · callback/"]
    L1 --> L2 --> L3
    L2 --> L4
    L3 -. "no imports from" .-> L1
```

**Dependency rules:**
- Interface code calls services only.
- Services orchestrate the domain and infrastructure.
- The domain does not import the interface layer or the HTTP client.
- The Primero client knows nothing about Django models; it takes and returns plain data classes.

### 4.3 Code organisation

```
apps/gateway/
├── gateway/                    # Django project: settings, urls, wsgi, test_settings
├── docker-compose.yml, Dockerfile, entrypoint.sh, .env.example, requirements/
└── primero/                    # the app below

primero/
├── apps.py                     # AppConfig
├── models.py                   # ClientCredential, Referral, Operation, Attempt, AuditEvent, GatewayState,
│                               # WorkerHeartbeat, JobRun, Alert, Outage
├── enums.py                    # OperationType, OperationStatus, Step, ErrorClass, NeedsActionCode, LinkageState
├── identifiers.py              # deterministic case UUID (UUIDv5), referral reference (LSR- + ULID)
├── health.py                   # readiness checks shared by /health and primero_check
├── alerts.py                   # open and resolve de-duplicated alerts (§14.4)
├── notify.py                   # e-mail and signed webhook notifications for alerts
├── migrations/
├── api/
│   ├── authentication.py       # ClientKeyAuthentication (DRF), source-IP check
│   ├── keys.py                 # client key format, hashing, constant-time compare
│   ├── middleware.py           # X-Request-ID, body size limit (413)
│   ├── throttling.py           # per-client rate limit (DD-14)
│   ├── serializers.py          # envelope + case serializers, field-level validation
│   ├── views.py                # Health, Services, Referrals, ReferralValidate, Updates, ReferralDetail,
│   │                           # OperationDetail
│   ├── errors.py               # error envelope, DRF exception handler, handler404/handler500
│   └── urls.py
├── services/
│   ├── submission.py           # submit_create_referral(), check_create() (dry run), submit_update()
│   ├── queries.py              # operation and referral status bodies
│   ├── operator_actions.py     # retry, cancel, resolve, clear circuit, revalidate (§8.10)
│   └── verification.py         # post-incident "verify deliveries since" (§10.7)
├── mapping/
│   ├── schema.json             # JSON Schema for the mapping file
│   ├── config.py               # MappingConfig, loader, CSV lookup tables, hash, hot reload
│   ├── transforms.py           # split_name, epoch_or_iso_to_date, lookup, trim, digits_only, ...
│   ├── engine.py               # build_create(), build_update()
│   └── drift.py                # compare the mapping with live Primero forms, lookups, locations, users
├── client/
│   ├── http.py                 # PrimeroHttp: requests.Session, TLS policy, timeouts, classify()
│   ├── auth.py                 # TokenProvider (acquire, renew, invalidate)
│   ├── api.py                  # PrimeroClient: create_case, refer_case, patch_case, get_case, list_referrals,
│   │                           # get_forms, get_lookups, get_locations, get_referral_recipients
│   └── errors.py               # PrimeroError hierarchy
├── worker/
│   ├── loop.py                 # Worker: run(), claim(), process(), drift gate, shutdown handling
│   ├── queue.py                # claim with SKIP LOCKED, lease, sweep (§11.2, Appendix C)
│   ├── executors.py            # CreateReferralExecutor, SendUpdateExecutor (step machines + reconciliation)
│   ├── reconcile.py            # PRIMERO_RECONCILE_MODE (automatic / assisted)
│   ├── circuit.py              # gateway-wide circuit breaker backed by GatewayState
│   └── alert_eval.py           # alert rules evaluated by the worker
├── crypto/
│   └── payload.py              # PayloadCipher (MultiFernet, key ids)
├── audit/
│   ├── writer.py               # record(): advisory lock + hash chain, allow-listed data keys
│   ├── chain.py                # hash computation shared by writer and verifier
│   ├── verify.py               # chain verification (primero_check --audit)
│   └── redaction.py            # logging.Filter that strips sensitive keys
├── admin.py                    # restricted, metadata-only admin + operator actions
├── admin_status.py             # configuration status page and mapping page (§12.4)
├── templates/admin/primero/    # status, mapping, operator action and operation pages
├── management/commands/
│   ├── primero_worker.py
│   ├── primero_check.py        # readiness (config, DB, login, drift, heartbeat, audit chain)
│   ├── primero_discover.py     # report of a Primero instance's configuration with draft mapping rows
│   ├── primero_mapping.py      # check / worksheet / show the mapping tables
│   ├── primero_ops.py          # bulk retry, revalidate, verify-since
│   ├── primero_client_key.py   # create / rotate / revoke OPENCHS client keys
│   └── primero_operator.py     # create a read-only admin operator
├── config/
│   ├── lesotho.mapping.yaml    # business configuration (no secrets)
│   ├── lesotho/*.csv           # code tables (OPENCHS code -> Primero ID), filled in and approved by the Ministry
│   └── mock.mapping.yaml       # mapping for development and tests against the mock
├── mock_primero/               # fake Primero API v2 (dev/test settings only)
│   ├── views.py  urls.py  store.py (state + fault scenarios)  config_data.py (forms, lookups, locations)
└── tests/                      # pytest: API, mapping, delivery, reconciliation, operators, alerts, audit
```

Not built yet: the retention purge (`primero_purge`), key rotation (`primero_rotate_keys`), the `changed_since` status feed and the optional status callback (§6.4).

### 4.4 What we reuse from the existing gateway

| Reused from `openchscfc` | How |
|---|---|
| Stack and pinned versions (Django 5.2, DRF 3.16, gunicorn, psycopg2, requests) | `requirements/base.txt` uses the same versions |
| Environment-driven settings with `python-dotenv` | `gateway/settings.py`; secrets only from the environment or secret store |
| Docker image and `entrypoint.sh` (database wait, migrations, static files) | Same pattern; the image runs as a non-root user and the worker skips migrations (`SKIP_MIGRATIONS=1`) |
| Compose layout with PostgreSQL 16 | `db`, `backend` and `primero_worker` services |
| Django admin and auth | Hosts the restricted operator views and the configuration status page |

---

## 5. Data design

All tables live in the `primero` app (prefix `primero_`). Timestamps are `timestamptz` and are set from the database clock (`now()`) wherever ordering matters.

### 5.1 Entity relationships

```mermaid
erDiagram
    CLIENT_CREDENTIAL ||--o{ OPERATION : submits
    REFERRAL ||--o{ OPERATION : has
    REFERRAL ||--o| REFERRAL : "re-referral of"
    OPERATION ||--o{ ATTEMPT : records
    OPERATION ||--o{ AUDIT_EVENT : "audited by"
    REFERRAL ||--o{ AUDIT_EVENT : "audited by"
    ALERT }o--|| GATEWAY_STATE : "evaluated against"
```

### 5.2 Tables

#### `primero_client_credential`

Credentials for systems allowed to call the inbound API (normally one per environment: the OPENCHS server).

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | uuid | PK | |
| `name` | varchar(100) | not null, unique | e.g. `openchs-lesotho-test` |
| `key_prefix` | char(8) | not null, unique | Public, for lookup and display |
| `key_hash` | char(64) | not null | SHA-256 of the secret part (keys are 256-bit random) |
| `allowed_ips` | inet[] | not null default `{}` | Empty means rely on nginx only |
| `is_active` | boolean | not null default true | |
| `created_at`, `last_used_at`, `revoked_at` | timestamptz | | |

#### `primero_referral`

One row per referral. It is the permanent link between the OPENCHS case and the Primero case.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | uuid | PK | |
| `referral_ref` | varchar(32) | not null, unique | Gateway-issued, e.g. `LSR-01JD…` (ULID), returned to OPENCHS |
| `client_id` | uuid | FK → client_credential | |
| `openchs_case_id` | varchar(64) | not null, index | |
| `openchs_referral_id` | varchar(64) | not null | unique (`client_id`, `openchs_referral_id`) |
| `service_code` | varchar(64) | not null | From the mapping's service table |
| `primero_case_uuid` | uuid | not null, unique | **Derived at intake**: UUIDv5(`PRIMERO_UUID_NAMESPACE`, `client.name + ':' + openchs_referral_id`). Re-referrals reuse the case UUID of the original referral |
| `primero_case_display_id` | varchar(64) | null | Read back after creation |
| `linkage_state` | varchar(16) | not null | `pending`, `case_created`, `referred`, `unresolved` |
| `parent_referral_id` | uuid | FK self, null | Set for re-referrals |
| `created_by` | varchar(150) | not null | OPENCHS agent identifier |
| `created_at`, `updated_at` | timestamptz | not null | |

#### `primero_operation`

The unit of work and the queue entry.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | uuid | PK | Returned to OPENCHS as `operation_id` |
| `seq` | bigserial | unique | Global order; used for per-referral ordering |
| `referral_id` | uuid | FK → referral, not null | |
| `client_id` | uuid | FK → client_credential | |
| `type` | varchar(20) | not null | `create_referral`, `send_update` |
| `update_type` | varchar(40) | null | For `send_update` (§8.6) |
| `idempotency_key` | varchar(100) | not null | unique (`client_id`, `idempotency_key`) |
| `request_fingerprint` | char(64) | not null | SHA-256 of the canonical request body; detects key reuse with different content |
| `status` | varchar(16) | not null | `queued`, `sending`, `retry_wait`, `delivered`, `needs_action`, `unresolved`, `failed`, `cancelled` |
| `step` | varchar(24) | not null | `create_case`, `refer`, `patch`, `fetch_display_id`, `done` |
| `attempt_count` | smallint | not null default 0 | Total attempts, for history |
| `retries_used` | smallint | not null default 0 | Transient failures counted against the retry budget. **Not incremented while the circuit is open, and reset when an outage ends** (§10.4) |
| `failed_at` | timestamptz | null | When the operation entered `failed`; used to re-queue outage-caused failures on recovery |
| `next_attempt_at` | timestamptz | null | Due time when `queued` / `retry_wait` |
| `lease_owner` | varchar(64) | null | Worker ID holding the lease |
| `lease_until` | timestamptz | null | |
| `last_error_class` | varchar(16) | null | `transient`, `permanent`, `auth`, `uncertain`, `config` |
| `last_http_status` | smallint | null | |
| `needs_action_code` | varchar(48) | null | Enumerated (§10.3) |
| `needs_action_detail` | varchar(300) | null | Non-sensitive (field path, HTTP status); never values |
| `mapping_version` | varchar(40) | not null | |
| `mapping_hash` | char(64) | not null | |
| `payload_ciphertext` | bytea | null | Encrypted mapped Primero payload; **nulled when terminal** |
| `payload_key_id` | smallint | null | Which encryption key |
| `subform_ids` | jsonb | not null default `{}` | `unique_id`s the gateway assigned to subform rows (for idempotent PATCH and reconciliation) |
| `initiated_by` | varchar(150) | not null | |
| `created_at`, `updated_at`, `completed_at` | timestamptz | | |

**Indexes:**
- `ix_op_due` on (`next_attempt_at`) WHERE `status IN ('queued','retry_wait')`;
- `ix_op_lease` on (`lease_until`) WHERE `status = 'sending'`;
- `ix_op_referral_seq` on (`referral_id`, `seq`);
- `ix_op_status` on (`status`), for the dashboard.

#### `primero_attempt`

History of every attempt, used as evidence. No request or response bodies are stored.

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | |
| `operation_id` | uuid FK | |
| `attempt_no` | smallint | |
| `step` | varchar(24) | |
| `started_at`, `finished_at` | timestamptz | |
| `outcome` | varchar(16) | `ok`, `transient`, `permanent`, `auth`, `uncertain` |
| `http_status` | smallint null | |
| `error_code` | varchar(64) null | e.g. `ReadTimeout`, Primero error `code` |
| `duration_ms` | integer | |
| `worker_id` | varchar(64) | |

#### `primero_audit_event`

Append-only. The application database role has `INSERT, SELECT` only on this table.

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | Chain order |
| `occurred_at` | timestamptz | |
| `event_type` | varchar(40) | §8.9 |
| `actor_type` | varchar(10) | `client`, `system`, `operator` |
| `actor_id` | varchar(150) | Client name, worker ID or operator username |
| `referral_id`, `operation_id` | uuid null | |
| `data` | jsonb | **Allow-listed keys only** (status, step, http_status, error_class, mapping_version, reason_code, …) |
| `prev_hash` | char(64) | |
| `hash` | char(64) | SHA-256(`prev_hash` ‖ canonical JSON of the row without `hash`) |

#### Supporting tables

| Table | Purpose | Key columns |
|---|---|---|
| `primero_gateway_state` | Key/value runtime state | `key` PK (`circuit`, `auth_pause`), `value` jsonb, `updated_at` |
| `primero_worker_heartbeat` | Liveness of each worker | `worker_id` PK, `hostname`, `pid`, `version`, `started_at`, `last_seen_at` |
| `primero_job_run` | Single-run guard for periodic jobs | `job_name` PK, `last_started_at`, `last_finished_at`, `last_result` |
| `primero_callback_outbox` | Durable queue of status notifications to OPENCHS (§6.4) | `id`, `operation_id`, `status`, `body` (status data only, no case content), `attempts`, `next_attempt_at`, `delivered_at`, `last_http_status` |
| `primero_outage` | One row per Primero outage (circuit opened → closed) | `id`, `opened_at`, `closed_at`, `failures_seen`, `operations_requeued` |
| `primero_alert` | Open alerts and de-duplication | `id`, `kind`, `dedup_key` (unique where `resolved_at` is null), `opened_at`, `last_notified_at`, `resolved_at`, `occurrences` |

### 5.3 Data lifecycle and retention

| Data | Created | Removed |
|---|---|---|
| Mapped payload (`payload_ciphertext`) | At intake | Set to NULL in the same transaction that moves the operation to `delivered` or `cancelled`. For any undelivered status (`queued`, `retry_wait`, `unresolved`, `failed`, `needs_action`) it is **kept until delivered or cancelled by an operator** and never purged automatically. Undelivered work older than the `PRIMERO_UNDELIVERED_ALERT_DAYS` thresholds raises escalating alerts |
| Referral, operation, attempt metadata | At intake / attempt | `primero_purge` after `PRIMERO_RETENTION_DAYS` (proposed 730), **only for terminal operations**; undelivered work is never purged |
| Audit events | Always | Purged after retention by a privileged maintenance role. The purge records a checkpoint event (the hash of the last purged row) so the remaining chain still verifies |
| Raw helpline payload | Never stored | n/a |

---

## 6. Interface design: inbound API

Base path: `/api/primero/v1/`. Content type: JSON (UTF-8). Maximum body: 256 KB (enforced in nginx and Django).

### 6.1 Authentication and common headers

| Header | Required | Meaning |
|---|---|---|
| `Authorization: Bearer ochs_<prefix>_<secret>` | yes | Client key. The prefix selects the row, the secret is hashed and compared in constant time. The row must be active and not revoked, and the source IP must be in `allowed_ips` when that is set |
| `Idempotency-Key` | yes on POST | 8–100 chars `[A-Za-z0-9_-]`. One key per agent confirmation |
| `X-Request-ID` | optional | Echoed back; generated if absent; used in logs |

### 6.2 Error envelope

```json
{
  "error": {
    "code": "validation_failed",
    "message": "The referral is missing required information.",
    "fields": [
      {"path": "case.narrative", "code": "required"},
      {"path": "case.clients[0].contact_sex_id", "code": "unmapped_value"}
    ],
    "request_id": "6c1f…"
  }
}
```

| HTTP | `code` | When |
|---|---|---|
| 400 | `malformed_request` | Invalid JSON or wrong types |
| 401 | `unauthenticated` | Missing, invalid or revoked key |
| 403 | `forbidden` | IP not allowed or client inactive |
| 404 | `not_found` | Unknown `referral_ref` or `operation_id` for this client, or unknown path under `/api/` |
| 409 | `referral_not_linked` | Send Update before the referral has a confirmed Primero case |
| 409 | `operation_in_progress` | Same idempotency key is still being processed in a concurrent request |
| 409 | `duplicate_referral` | The same `openchs_referral_id` was already submitted under another idempotency key |
| 405 | `method_not_allowed` | Wrong HTTP method |
| 406 | `not_acceptable` | `Accept` excludes JSON |
| 413 | `payload_too_large` | Body over the limit (checked from `Content-Length`) |
| 415 | `unsupported_media_type` | Body is not `application/json` |
| 422 | `validation_failed` | Business validation or mapping failed; `fields` lists every problem |
| 422 | `idempotency_key_reused` | Same key, different body |
| 422 | `service_inactive` | Service code unknown or inactive |
| 429 | `throttled` | Rate limit; `Retry-After` is set |
| 500 | `server_error` | Unexpected error; nothing about the request is echoed |
| 503 | `not_ready` | Mapping failed to load or the gateway is in maintenance |

Every error the gateway produces, including DRF's own (parse errors, wrong media type, wrong method, throttling), uses this envelope. A path under `/api/primero/v1/` that matches no endpoint is answered `not_found` in the same envelope by a final catch-all route (so no route list leaks, even with `DEBUG` on); the project's `handler404` and `handler500` do the same for any other `/api/` path and for unhandled exceptions outside DRF. Paths outside `/api/` keep Django's default pages.

### 6.3 Endpoints

#### `GET /services`

Returns the services OPENCHS may offer on the Refer screen, taken from the mapping file.

```json
{"mapping_version": "lesotho-1.0.0", "version": "lesotho-1.0.0",
 "services": [{"code": "health_medical_service", "name": "Health and medical care",
               "label": "Health and medical care", "active": true}]}
```

`version` and `name` are aliases of `mapping_version` and `label`, so a client written for either spelling works (the OPENCHS mock gateway uses `version` and `name`). Clients should ignore keys they do not know.

#### `POST /referrals/validate` (dry run)

Same authentication, rate limit and request body as `POST /referrals`; no `Idempotency-Key`. It runs the same checks as a real submission (structure, the active mapping, service active, consent rules) but stores nothing, queues nothing and never calls Primero. It answers **200** even when the referral is not valid, so a client sees every problem in one call:

```json
{"valid": false, "mapping_version": "lesotho-1.0.0", "sending_blocked": false,
 "issues": [{"path": "case.clients[0].contact_sex_id", "code": "unmapped_value"}]}
```

`issues` uses the same `{path, code}` shape as `fields` in §6.2, including structure errors (`required`, `invalid`, ...); values are never returned. `sending_blocked` is true while the drift check (§8.4.5) blocks delivery: a valid referral would then be accepted but wait in the queue. 401 and 503 behave as on the real endpoint.

#### `POST /referrals` (Create Referral)

Request: an envelope (`referral`) plus the helpline case object (`case`). Appendix A has a full example.

| Field | Type | Rules |
|---|---|---|
| `referral.openchs_referral_id` | string | Required; unique per client |
| `referral.service_code` | string | Required; active in the mapping |
| `referral.initiated_by` | string | Required; agent identifier for audit |
| `referral.confirmed_at` | datetime | Required |
| `referral.emergency` | bool | Default false; enables the emergency minimum-data profile |
| `referral.partial` | bool | Default false; allows missing optional fields to follow by update |
| `referral.reporter_anonymous` | bool | Required |
| `referral.supervisor_consulted` | bool | Default false |
| `referral.abr_id` | string | Optional. If present: 12 digits, first digit 0/1, seventh digit 1/2 |
| `referral.consent.status` | enum | `given`, `declined`, `withdrawn`, `not_obtainable` |
| `referral.consent.lawful_basis` | enum | `consent`, `vital_interests` |
| `referral.consent.obtained_from` | enum | `child`, `caregiver`, `other` |
| `referral.consent.supervisor_authorised_by` | string | Required when `lawful_basis = vital_interests` |
| `case` | object | The helpline case object, which must contain `id`, `narrative` and `clients[0]` (the child). Optional: `perpetrators[]`, `reporter_*`, `cat_id_*`, location and incident fields |

Processing:
1. Authenticate.
2. Idempotency check (§8.2).
3. Validate the envelope.
4. Run the mapping engine.
5. On problems, return 422 with all of them.
6. On success, persist referral, operation and audit in one transaction.
7. Return 202.

```json
{"operation_id": "0d5c…", "referral_ref": "LSR-01JD…", "status": "queued",
 "status_url": "/api/primero/v1/operations/0d5c…"}
```

A replay with the same key and body returns the **same** body with HTTP 200.

#### `POST /referrals/{referral_ref}/updates` (Send Update)

| Field | Type | Rules |
|---|---|---|
| `update.type` | enum | `supplementary_information`, `complete_partial`, `correction`, `re_referral` (others only if enabled in the mapping) |
| `update.reason` | string | Required for `correction` and `re_referral` |
| `update.initiated_by` | string | Required |
| `update.service_code` | string | Required for `re_referral` |
| `consent` | object | Optional; same shape as `referral.consent`. See below |
| `case` | object | Only the fields being added or changed |

**As implemented (#40):** the `case` object may only contain top-level keys that an approved case rule maps (not the reference field, and not rules that depend on the referral envelope or a `when` condition, such as the reporter phone). A key on `protected_targets` or `never_send` is refused with `protected_field`, any other key with `not_updatable`; an update that maps to nothing gets `{"path": "case", "code": "required"}`. A disabled type gets `update.type: disabled`. `correction` adds a "Correction" note row built from `update.reason`. `re_referral` is refused with `update.type: not_supported` until its executor exists, and `complete_partial` sends the supplied mapped fields without first checking that they were empty in Primero. The idempotency fingerprint includes the `referral_ref`. The 409 is checked after the idempotency replay.

**Consent on updates (§8.6):** if the body carries `consent` with `status` `withdrawn` or `declined`, the update is refused with 422 `validation_failed` and the field issue `{"path": "consent.status", "code": "consent_withdrawn"}`, unless `lawful_basis` is `vital_interests` and `supervisor_authorised_by` names a supervisor. Nothing is queued.

The referral's linkage must be `referred`, otherwise the request gets a 409 `referral_not_linked`. A `re_referral` creates a new `primero_referral` row with `parent_referral_id` and reuses the same `primero_case_uuid`, because it is a new referral on the existing case. The response is the same shape as Create.

#### `GET /operations/{operation_id}`

```json
{"operation_id": "0d5c…", "referral_ref": "LSR-01JD…", "type": "create_referral",
 "status": "delivered", "display_status": "Delivered",
 "primero_case_display_id": "a1b2c3d", "attempts": 1,
 "needs_action": null, "updated_at": "…"}
```

`display_status` maps internal statuses to the agent vocabulary:

| Internal | Display |
|---|---|
| `queued`, `retry_wait` | Queued |
| `sending` | Sending |
| `delivered` | Delivered |
| `failed` | Failed |
| `needs_action`, `unresolved` | Needs Action |
| `cancelled` | Cancelled |

`needs_action` = `{"code": "unmapped_value", "detail": "case.cat_id_1"}`. It never contains values.

#### `GET /operations?changed_since=<cursor>`

Returns this client's operations whose status changed after the cursor, in change order, with a `next_cursor`. OPENCHS uses it to catch up after its own downtime or a missed callback, without polling each operation. The cursor is opaque (it encodes the change sequence).

#### `GET /referrals/{referral_ref}`

Returns the linkage state, the Primero display ID, and the latest operation of each type.

#### `GET /health`

| Mode | Check |
|---|---|
| `?probe=live` | Process up |
| `?probe=ready` | DB reachable, mapping loaded, a worker heartbeat in the last 2 minutes |

Returns 200 or 503 with `{"checks": {...}}`, with no data. It is allow-listed in nginx for the monitoring host.

### 6.4 Optional status callback to OPENCHS

This is enabled when `PRIMERO_CALLBACK_URL` is set. On every status change, the worker sends:

```http
POST {PRIMERO_CALLBACK_URL}
X-Gateway-Signature: t=1731400000,v1=<hex HMAC-SHA256(secret, t + "." + body)>
Content-Type: application/json

{"operation_id": "...", "referral_ref": "...", "status": "delivered",
 "display_status": "Delivered", "primero_case_display_id": "...", "occurred_at": "..."}
```

- **Receiver verification:** check the signature and reject anything more than 5 minutes old.
- **Delivery:** through the durable `primero_callback_outbox`.
  - A notification is written in the same transaction as the status change, and the `CallbackDispatcher` job sends it.
  - Failures are retried at `PRIMERO_CALLBACK_RETRY_MINUTES` (default 1, 5, 15 and 60 minutes, then hourly for up to 72 h).
  - While OPENCHS is down, notifications wait and are sent in order when it returns.
  - Notifications older than the window are removed from the outbox; the status is still available through polling and `changed_since`.
- Status queries (`GET /operations/{id}` and `changed_since`) remain the source of truth. The callback only makes updates arrive faster.

---

## 7. Interface design: Primero client

The upstream behaviour documented for Primero v2 is the starting point. Every item marked ✱ must be confirmed on the Lesotho environment (§18).

| Purpose | Call | Expected success | Handling notes |
|---|---|---|---|
| Login | `POST /api/v2/tokens` `{"user": {"user_name": "...", "password": "..."}}` | 200, JWT in the `Authorization` response header ✱ | Token kept in memory with expiry |
| Logout | `DELETE /api/v2/tokens` | 200/204 | On worker shutdown |
| Create case | `POST /api/v2/cases` `{"data": {"id": "<uuid>", "module_id": "primeromodule-cp", …}}` | 200/201 with body, or 204 without ✱ | 409 means a case with this UUID exists ✱ → reconcile |
| Refer | `POST /api/v2/cases/{uuid}/referrals` `{"data": {"transitioned_to": "<user>", "service": "<code>", "notes": "…", "consent_overridden": <bool>}}` ✱ | 200/201 | Recipient from the service table |
| Update | `PATCH /api/v2/cases/{uuid}` `{"data": {...}}` | 200 | Subform rows carry gateway `unique_id`s so repeats merge, not append ✱ |
| Read case | `GET /api/v2/cases/{uuid}?fields=id,case_id_display,<checked fields>` | 200 / 404 | Reconciliation and display ID |
| List referrals | `GET /api/v2/cases/{uuid}/referrals` | 200 | Reconciliation of the refer step |
| Forms / lookups | `GET /api/v2/forms`, `GET /api/v2/lookups?per=1000` | 200 | Drift check and readiness only |

**Primero error body** (documented): `{"errors": [{"code": ..., "status": ..., "resource": ..., "message": ..., "detail": "<field>"}]}`. The client keeps only `status`, `code` and `detail` (the field name), never `message` text that might echo values.

**HTTP policy:**
- `requests.Session` with an HTTPS adapter; minimum TLS 1.2 via an SSL context;
- certificate verification always on, with an optional custom CA bundle;
- connect timeout 5 s, read timeout 30 s (configurable);
- no automatic retries at the HTTP layer, because retries are owned by the worker;
- the user agent identifies the gateway version.

---

## 8. Component design

### 8.1 API layer (`api/`)

- `ClientKeyAuthentication(BaseAuthentication)`:
  - parses the header and looks up `key_prefix`;
  - `hmac.compare_digest(sha256(secret), key_hash)`;
  - checks `is_active`, `revoked_at` and IP;
  - updates `last_used_at` at most once a minute.
- Serializers validate structure and types only. Business validation is done by the mapping engine, so the rules live in one place.
- Views are thin and delegate to `services.submission` and `services.queries`. `POST /referrals/validate` calls `submission.check_create`, which runs the same mapping as a real create and persists nothing.
- The exception handler also wraps DRF's own errors (415, 406, 405, 429) and `middleware.py` answers an oversized `Content-Length` with 413, so every response of the API follows §6.2.
- A custom DRF exception handler produces the §6.2 envelope. Unexpected exceptions return 500 with the request ID only.
- DRF throttling (`api/throttling.py`): 60 requests per minute per client (`PRIMERO_API_THROTTLE`), as protection against runaway loops. Counters are shared through Redis (DD-14); a refused request gets 429 `throttled` with `Retry-After`. If Redis is unreachable, the request is allowed and a warning is logged.

### 8.2 Submission service (`services/submission.py`)

```python
def submit_create_referral(client, idem_key, body) -> SubmissionResult
def submit_update(client, referral_ref, idem_key, body) -> SubmissionResult
```

`check_create(body) -> (config, issues)` is the dry run used by `POST /referrals/validate`: step 3 below only, with no idempotency lookup and no writes.

Algorithm for create:

1. `fp = sha256(canonical_json(body))`.
2. Look up an operation by (`client`, `idem_key`):
   - found with the same `fp`: return its current representation (replay, HTTP 200);
   - found with a different `fp`: raise `IdempotencyKeyReused` (422).
3. `result = mapping.engine.build_create(body, config)`. If `result.issues`, raise `ValidationFailed(result.issues)` (422).
4. In one `transaction.atomic()`:
   - insert `Referral` with `primero_case_uuid = uuid5(namespace, client.name + ':' + openchs_referral_id)`;
   - insert `Operation` with `status = queued`, `step = create_case`, `next_attempt_at = now()`, `payload_ciphertext = cipher.encrypt(result.payload_bundle)`, the mapping version and hash, and `subform_ids` from the engine;
   - write audit events `referral_submitted` and `operation_queued`.
5. If the insert raises `IntegrityError` on the idempotency unique constraint (a concurrent duplicate), go back to step 2 and return the winner's representation.
6. Return a 202 representation.

`payload_bundle` holds everything the worker needs:

```json
{
  "case": {"data": {...}},
  "referral": {"data": {...}},
  "readback_fields": ["case_id_display"]
}
```

For updates it holds `{"patch": {"data": {...}}}`, or the referral part for re-referral.

### 8.3 Mapping configuration (`mapping/config.py`)

- Loaded from `PRIMERO_MAPPING_FILE` on first use and **hot reloaded**: `get_mapping()` stats the mapping file and every lookup CSV it includes on each call, keyed on `(mtime_ns, size)`, and reloads when any of them changed. No restart of the backend or the worker is needed. `clear_cache()` forces a reload (tests).
- A lookup table in the YAML is either an inline dict or a path to a CSV worksheet, relative to the YAML file's directory (§12.3). A loaded CSV row has the same shape as an inline row, so the engine, transforms, drift check and discovery are unaware of the difference.
- Validated against `schema.json`, then semantically:
  - every lookup referenced exists;
  - every active service has a recipient;
  - update types are known;
  - the deny-list is present.
- CSV validation errors are reported as `file:line: problem`: duplicate code, `approved` with a blank Primero ID, a Primero ID without an expected label, a bad `approved` value, a wrong header.
- **If validation fails (at start or after an edit), the gateway is in "not ready" mode:** the API returns 503 and the worker does not claim work. The error is shown on the configuration status page.
- `mapping_version` comes from the file, and `mapping_hash` = SHA-256 of the YAML bytes followed by every included CSV's bytes (tables in name order), so editing a CSV changes the hash. Both are stamped on every operation. The drift check re-runs when the hash changes.
- A bad edit is never cached: while the file is invalid the API answers 503 and the worker pauses, and the next valid save recovers on its own. Running operations keep the payload they were mapped with. Raise `version` when changing approved rows, so operations can be traced to a mapping.
- `manage.py primero_mapping check|worksheet|show` validates the mapping, exports a table (optionally with every OPENCHS code not yet listed as a blank row) and prints it. It outputs codes, labels and counts only.

### 8.4 Mapping engine (`mapping/engine.py`)

#### 8.4.1 Rule model

Each target field is described by a rule:

```yaml
- target: name_first
  source: case.clients[0].contact_fullname
  transform: split_name.first
  required: true          # gateway refuses to send without it
  when: null              # optional condition: "<path>" or "not <path>" (no expression language)
```

**Transforms** are pure functions in `transforms.py`:
- `trim`, `split_name.first|middle|last`;
- `epoch_or_iso_to_date`, `age_from_value`, `digits_only`;
- `lookup:<table>`, `multi_lookup:<table>`;
- `constant:<value>`, `bool`;
- `location_code`;
- `note_entry` (builds a subform row with a gateway `unique_id`).

#### 8.4.2 Algorithm

```
build_create(body, cfg):
    ctx = {referral: body.referral, case: body.case}
    profile = cfg.profiles["emergency" if referral.emergency else "standard"]
    out, issues, subform_ids = {}, [], {}
    for rule in cfg.case_rules:
        if rule.when and not eval_condition(rule.when, ctx): continue
        raw = resolve_path(ctx, rule.source)            # missing → None
        if is_blank(raw):
            if rule.target in profile.required or rule.required:
                issues.append(Issue(rule.source, "required"))
            continue                                     # never default, never placeholder
        try:
            value = apply_transform(rule.transform, raw, cfg)
        except UnmappedValue:
            issues.append(Issue(rule.source, "unmapped_value")); continue
        except InvalidValue as e:
            issues.append(Issue(rule.source, e.code)); continue
        set_path(out, rule.target, value)                # supports subform rows
    enforce_deny_list(out, cfg.never_send)              # defensive; raises if violated
    referral_part = build_referral_part(body.referral, cfg)   # recipient, service, notes, consent flag
    return MappingResult(payload_bundle=…, issues=issues, subform_ids=…)
```

#### 8.4.3 Rules that are always enforced

| Rule | Behaviour |
|---|---|
| Missing stays missing | No placeholder strings, dates or phone numbers are ever produced |
| No guessing | A value without a row in its code table → `unmapped_value` |
| Anonymous reporter | All `reporter.*` rules have `when: not referral.reporter_anonymous` |
| Alleged perpetrator | Perpetrator fields go to the incident subform; relationship is mapped through its own table |
| Consent | `consent_for_services` and `disclosure_other_orgs` are true only when `consent.status = given`. `legitimate_basis` is `[consent]` or `[vital_interests]`. `vital_interests` requires `supervisor_authorised_by`, and the referral then sets `consent_overridden: true` (to be confirmed with Primero) |
| ABR ID | Structure re-validated (12 digits, first 0/1, seventh 1/2); a sex mismatch is warned in OPENCHS and recorded. Target field set in the mapping file |
| Reference back to the helpline | `other_org_reference_no` (or the agreed field) = OPENCHS case ID, so Ministry users and reconciliation can recognise our case |
| Never sent | `never_send` deny-list paths (case plan, recordings, attachments, file links, tokens) are checked on the final payload |
| Ministry-owned fields | For updates, a `protected_targets` list (status, workflow, owner, assignments, approvals, referral/transfer fields) can never be written |

#### 8.4.4 Lesotho-specific constraints the mapping must handle

These come from the Lesotho instance's configuration and shape the first mapping file:

- **Required child fields in Primero forms:** `name_first`, `name_last`, `sex` (`male`, `female`, `other`) and `age`. The gateway marks them `required` in the standard profile, so a referral missing them is rejected at intake with a clear message, never filled in. Whether the API itself enforces them, and whether an estimated age (`estimated: true`) is acceptable, must be confirmed on the Lesotho environment (T-07, §18).
- **Protection-concern IDs carry rewritten labels.** For example, `neglect` is labelled "Mental Health Issues" and `abandonment` "Domestic violence". The code table therefore stores, for every row, the Primero ID **and the expected label**. The drift check (§8.4.5) refuses to send if a label no longer matches.
- **Locations** have two working levels (10 district-level and 78 sub-district entries) and use location codes. Village and community council are separate free-text fields.
- **No ABR ID field and no single narrative field yet.** Both targets are left empty in the mapping until agreed. The engine then reports a configuration issue, so referrals cannot be submitted until the targets are set.
- **No "Child Helpline 116" value** in the source-of-referral options. A constant is set once the value is added.

**OPENCHS source conventions** (observed on the OPENCHS test instance; confirm on Lesotho's):

- **Codes, not labels.** Code tables are keyed by OPENCHS category IDs:
  - sex: `contact_sex_id`, under the "Gender" root 120, where `121` is Male and `122` is Female;
  - the main case category: `cat_id_1`, for example `362263` "^Abuse^Physical Violence".
  OPENCHS also sends labels (`contact_sex`, `cat_1`), but labels can be edited, so they are never used for mapping.
- **`0` means "not recorded"** in OPENCHS ID, age and date-of-birth fields. The mapping lists `unset_values: ["0"]`, and such values are treated as absent: never sent as age 0 or a 1970 birth date. A required field holding `0` is reported as `required`.
- **Gender codes with no Primero equivalent are held, not guessed.** "Unknown" (`361948`) and "Hermaphrodites" (`361947`) need a Ministry decision.
- **Information-inquiry categories are not protection concerns.** Mapping them is a Ministry decision. Until then a referral carrying one is refused with `unmapped_value` on `case.cat_id_1`.
- **Service codes** are the OPENCHS "Ministry service" codes: `child_protection_service`, `psychosocial_service`, `health_medical_service`, `family_tracing_service` and `legal_assistance_service`. They follow Primero's stock service-type IDs.
- **ABR ID** sits on the OPENCHS client record (`abr_id`, issuer `NICR`) and is sent as `referral.abr_id`.

`scripts/openchs_send_referral.py` is a reference OPENCHS-side client that builds this request from a live OPENCHS case.

#### 8.4.5 Drift check (`mapping/drift.py`)

`primero_check --drift`, the status page ("Run drift check now") and the worker run the check. The worker runs it every `PRIMERO_DRIFT_CHECK_MINUTES`, and within a minute of the mapping file changing. The check reads forms, lookups, locations and the account's refer-to user list, never case data.

| Finding | Blocks sending when | Otherwise |
|---|---|---|
| `field_missing`: a rule, consent or reference target is not a field of the module's case forms | always | n/a |
| `option_missing`: a lookup row's `primero_id` is not an option of its target field (options come from the field's own `option_strings_source`: a lookup, inline options or `Location`) | the row is approved | warning |
| `label_changed`: the option's label differs from `expected_label` (whitespace and case ignored) | the row is approved | warning |
| `option_missing` on the consent basis field (`consent`, `vital_interests`) | always | n/a |
| `recipient_missing` / service type not an option | the service is active | warning |
| `primero_required_unmapped`, `options_unverifiable`, `recipients_unverified` | never | warning |

The result is stored in `GatewayState` key `drift` and shown on the status page and in `/health` (`drift: ok / blocked / not_checked`). A blocking result opens a `config_drift` alert and audits `config_drift`, and the worker claims nothing. The next passing check resolves the alert, audits `config_loaded` (`reason_code: drift_cleared`) and resumes sending. If Primero cannot be read, the previous result stands.

`primero_discover` reads the same endpoints and writes a Markdown description of the instance: case fields, option lists, locations, recipients, draft mapping rows with `primero_id` and `expected_label` filled in, and the drift findings for the current mapping. It is used to fill in the mapping when a new environment is connected, and it changes no state.

### 8.5 Create Referral executor (`worker/executors.py`)

Step machine; the `step` column is persisted after each successful step.

| Step | Call | On success | On 409 | On other failure |
|---|---|---|---|---|
| `create_case` | `create_case(uuid, case_data)` | linkage `case_created` → `refer` | `reconcile_create()` → if the case exists and carries our reference: `refer`; else `needs_action: uuid_conflict` | Classify (§10) |
| `refer` | `refer_case(uuid, referral_data)` | linkage `referred` → `fetch_display_id` | n/a | Classify; a permanent refusal → `needs_action: referral_refused` (the case exists; fix the recipient, resume at `refer`) |
| `fetch_display_id` | `get_case(uuid, fields=[case_id_display])` | Store the display ID → `done` | n/a | **Not blocking:** go to `done` and schedule a display-ID backfill job |
| `done` | n/a | `status = delivered`, `completed_at`, payload nulled, callback, audit | | |

### 8.6 Send Update executor

| Update type | Primero call | Notes |
|---|---|---|
| `supplementary_information` | `PATCH` adding a note row (`unique_id` from `subform_ids`) | Narrative additions |
| `complete_partial` | `PATCH` setting mapped fields that were empty | The engine refuses `protected_targets` |
| `correction` | `PATCH` with a correction note plus approved field corrections | Never changes case status, so "prank" is information only |
| `re_referral` | `refer_case` on the existing UUID with the new service | Linked new referral row |

Consent: an update may carry the current `consent`. Withdrawn or declined consent refuses the update (`consent_withdrawn` on `consent.status`) unless the basis is `vital_interests` with a named supervisor, the same override as on create (§8.4.3). The rule is applied by `build_update`, before anything is queued.

Ordering: an update is claimable only when every earlier operation of the same referral is terminal (§11.3). Uncertain outcome: reconcile by `get_case` and check that the note `unique_id` or the field values are present (§8.7).

### 8.7 Reconciler (`worker/reconcile.py`)

| Uncertain step | Check | Found | Not found | Check failed |
|---|---|---|---|---|
| `create_case` | `get_case(uuid)` | Verify our reference field → continue at `refer` | Resend create with the **same** UUID | Stay `unresolved`; retry the check on the transient schedule |
| `refer` | `list_referrals(uuid)` for one to our recipient/service after `lease_started` | `referred` → continue | Resend refer | as above |
| `patch` | `get_case(uuid, fields=…)` and look for the note `unique_id` or values | `done` | Resend the same PATCH (idempotent by `unique_id`) | as above |

Each decision writes an audit event `reconciled` with `{step, check_http_status, decision}`.

If the integration role is not allowed these reads, `PRIMERO_RECONCILE_MODE=assisted` sends `unresolved` operations to the admin queue. An operator confirms the outcome with a reason and evidence reference (§8.10).

Implementation (`worker/reconcile.py`, `worker/queue.py`): the mode is read from settings (`automatic` default; any other value than `automatic` or `assisted` stops start-up). In `assisted` mode the claim query does not include `unresolved`, so the worker never reads Primero to decide and never resends an uncertain step; the operation waits until an operator uses Resolve uncertain, which moves it to `queued` with the operator's answer. Nothing else changes: leases that expire still become `unresolved`, and the `unresolved_stuck` alert still fires, so waiting operations are not forgotten. The status page shows the mode.

### 8.8 Primero client (`client/`)

```python
class TokenProvider:
    def get(self) -> str                 # returns a valid token; renews if < margin left
    def invalidate(self) -> None

class PrimeroClient:
    def create_case(self, uuid: UUID, data: dict) -> CreateResult        # CREATED | EXISTS(409)
    def refer_case(self, uuid: UUID, data: dict) -> None
    def patch_case(self, uuid: UUID, data: dict) -> None
    def get_case(self, uuid: UUID, fields: list[str]) -> dict | None     # None on 404
    def list_referrals(self, uuid: UUID) -> list[dict]
    def get_forms(self) -> list[dict]; def get_lookups(self) -> list[dict]
    def logout(self) -> None
```

- Every call goes through `_request()`, which:
  - injects the token;
  - on a 401, invalidates the token, logs in again and repeats **once**;
  - a second 401 raises `AuthError`;
  - classifies exceptions into the `PrimeroError` hierarchy (§10.1).
- The token lives in the worker process memory and is never persisted. Each worker process logs in independently, which is acceptable at this volume.

### 8.9 Audit writer (`audit/writer.py`)

```python
def record(event_type, actor_type, actor_id, *, referral=None, operation=None, data=None)
```

- Inside the caller's transaction:
  1. `SELECT pg_advisory_xact_lock(<audit lock id>)`;
  2. read the last `hash`;
  3. compute the new hash;
  4. insert.

  The lock is held only until commit; volume is low.
- `data` is filtered against an allow-list of keys. Unknown keys are dropped and counted in a metric.
- **Event types:**
  - `referral_submitted`, `update_submitted`, `validation_rejected`, `operation_queued`;
  - `attempt_started`, `step_succeeded`, `attempt_failed`;
  - `marked_unresolved`, `reconciled`, `delivered`, `needs_action`, `failed`;
  - `manual_retry`, `revalidated`, `manual_resolve`, `cancelled`, `verification_mismatch`;
  - `config_loaded`, `config_drift`, `auth_paused`, `circuit_opened`, `circuit_closed`;
  - `client_key_created`, `client_key_revoked`, `admin_viewed`, `purge_run`.
- `audit/verify.py` walks the chain and reports the first broken link (`primero_check --audit`).
- `audit/redaction.py` provides `RedactingFilter`, attached to the `primero` and `requests`/`urllib3` loggers. It masks `Authorization`, `password`, `token`, and any dict/JSON content, and refuses to emit request or response bodies.

### 8.10 Admin and operator actions (`admin.py`)

- Access only for the `primero-operators` group (staff plus group check), behind nginx protection (allow-list / SSO / 2FA at the proxy).
- **Views:**
  - **Operations list:** filters by status, type, error class and age. Columns are metadata only.
  - **Operation detail:** attempts timeline and audit trail. **No payload viewer.**
  - **Referrals list:** linkage state, display ID.
  - **Alerts:** open and resolved.
  - **Configuration status page** (§12.4).
- **Actions** (each needs a reason, and each writes an audit event):

| Action | Allowed from | Effect |
|---|---|---|
| Retry now | `failed`, `retry_wait` | Runs the reconciler first; if safe → `queued` with `retries_used` reset |
| Bulk retry | A filter of `failed` operations (time window, error class) | Same as Retry now for each operation, in `seq` order, at the normal drain rate (§10.6) |
| Verify deliveries since… | A time window | Post-incident check (§10.7): reads each delivered case UUID in the window and re-queues any that Primero no longer has. Re-creation uses the same deterministic UUID |
| Resolve uncertain | `unresolved` (assisted mode) | Operator selects "exists in CPIMS+" (with Primero display ID as evidence) or "does not exist" → continues accordingly |
| Re-validate | `needs_action` for `config` issues | Re-runs the mapping with the current config. **This is only possible while the payload is still held encrypted.** Data problems must instead be fixed in OPENCHS and resubmitted |
| Cancel | Any non-terminal status before `create_case` succeeded | `cancelled`, payload removed |
| Clear circuit / auth pause | Gateway state | Resumes sending after a fix |

Decisions made in the implementation (`services/operator_actions.py`):

- **Reasons are codes, never free text**, stored as `reason_code`: `primero_recovered`, `credentials_fixed`, `config_fixed`, `transient_cleared` (retry); `duplicate_submission`, `submitted_in_error`, `withdrawn_by_openchs` (cancel); `checked_in_primero`, `confirmed_with_primero_admin` (resolve); `other_documented` (all). Each action accepts only its own subset.
- **Resolve uncertain** records `resolution` = `exists` or `absent`. "Exists" at `create_case` requires the Primero display ID (validated, at most 64 characters of letters, digits and `. _ / -`), stored on the referral and not in the audit data; the operation continues at `refer`. At `refer` it continues at `fetch_display_id`. "Absent" re-sends from the same step. Only Create Referral operations can be resolved as existing. The operator's answer replaces the reconciliation read.
- **Retry now** does not call Primero itself: it moves the operation to `queued`, and the worker reconciles first whenever `last_error_class` is `uncertain`.
- **Cancel** is refused for `unresolved` and `sending`, and for Create Referral once `create_case` has succeeded. For `unresolved` the message tells the operator to resolve the uncertain outcome first: the case may already exist in Primero, and no state shows it absent while the operation is still unresolved (a reconciliation that finds it absent resends in the same run). Cancelling an unresolved operation is therefore not offered.
- **Retry now** also accepts `needs_action` with code `forbidden`, `not_found` or `referral_refused` while the payload is held (§10.3: fix outside the gateway, then retry). `uuid_conflict` (a case that is not ours), `validation_*` (the payload itself is wrong) and the mapping codes are refused. If the operation ever had an `uncertain` attempt at its current step, it is marked `uncertain` again so the worker reconciles before resending; a create always uses the deterministic UUID.
- **Re-validate** (`revalidate`) cannot map case data again: the original OPENCHS request is not stored, only the encrypted, already mapped payload (§5). So `unmapped_value` and `config_missing_target` are refused with "fix it in OPENCHS and resubmit". What the mapping still controls after intake is the referral recipient and service, so `referral_refused` is re-validated by rebuilding `transitioned_to`, `service` and `notes` from the current mapping, re-encrypting the payload, recording the new mapping version and hash, and re-queueing at the same step. It is refused while the mapping is invalid, while the drift check blocks, when the service is not active, when the payload is gone, or when nothing would change. Reason codes: `config_fixed`, `other_documented`. The event is `revalidated` with `needs_action_code`, the reason code and the new mapping version.
- **Bulk operations** are the `primero_ops` command (§16.5). Each operation goes through the same service function as the admin action, one at a time in `seq` order, with a reason code from the fixed list and an audit event as the operator; `--dry-run` runs the checks and writes nothing. Re-queued work drains at the worker's normal rate (§10.6).
- **Mapping page** (`/admin/primero/mapping/`), same operator gate as the status page: active file, version, short hash, approval block, counts of approved and unapproved lookup rows, each lookup row (OPENCHS code, label, Primero ID, expected label, approved) with the live label finding from the last drift result (shown only when that result is for the same mapping hash, otherwise "not checked"), and the services table (code, label, service type, recipient, active). Read-only; no case content.
- **Clear circuit** closes an open or half-open circuit (including an authentication pause) and resolves the `circuit_open` alert; it writes `circuit_closed` as the operator.

### 8.11 Worker (`worker/loop.py`)

```
run():
    register heartbeat; install SIGTERM/SIGINT handler → stopping = True
    while not stopping:
        heartbeat()
        run_due_jobs()                       # sweeper, alerts, drift, purge, backfill (single-run via JobRun lock)
        if gateway_paused(): sleep(poll); continue
        ops = claim(batch=PRIMERO_WORKER_BATCH)   # §11.2
        if not ops: sleep(PRIMERO_WORKER_POLL_SECONDS); continue
        for op in ops: process(op)          # sequential within a process
    logout(); remove heartbeat

process(op):
    bundle = cipher.decrypt(op.payload)
    executor = executor_for(op.type)
    try:
        outcome = executor.run_from(op.step, bundle)    # HTTP calls happen here, no DB transaction open
    except PrimeroError as e:
        outcome = Outcome.from_error(e)
    persist_outcome(op, outcome)             # short transaction, verifies lease ownership (§11.2)
```

**Periodic jobs:**

| Job | Default interval | What it does |
|---|---|---|
| `LeaseSweeper` | 60 s | `sending` with an expired lease → `unresolved` (never back to queued) |
| `CircuitProbe` | While the circuit is open: starts at `PRIMERO_CIRCUIT_COOLDOWN_SECONDS` and doubles up to `PRIMERO_CIRCUIT_PROBE_MAX_SECONDS` | Lightweight `GET /forms?per=1`; success moves the circuit to half-open (§10.4) |
| `OutageRecovery` | When the circuit closes | Resets `retries_used` for waiting operations, re-queues operations that failed with a transient error during the outage, closes the `primero_outage` record (§10.6) |
| `CallbackDispatcher` | 15 s | Sends due rows of `primero_callback_outbox` |
| `AlertEvaluator` | 60 s | Evaluates the §14.4 rules; opens or resolves alerts; sends notifications |
| `DriftCheck` | 60 min | §8.4.5 |
| `DisplayIdBackfill` | 5 min | Fills missing display IDs |
| `Purger` | Daily at a configured hour | Retention |

**Graceful shutdown:** finish the current operation, do not claim new ones, release nothing (leases expire naturally), log out and exit 0.

### 8.12 Extension point: inbound updates (future)

Not built now. The design leaves room for it:
- a `primero_inbound_event` table;
- a `poller` job that reads `GET /cases/{uuid}/referrals` and `/transitions` for open referrals, or a webhook receiver;
- delivery to OPENCHS through the same callback/status channel.

None of the current tables or APIs need to change.

---

## 9. Processing design: flows, states, transactions

### 9.1 Create Referral (normal path)

```mermaid
sequenceDiagram
    participant O as OPENCHS
    participant A as API (web)
    participant D as PostgreSQL
    participant W as Worker
    participant P as Primero
    O->>A: POST /referrals (key, Idempotency-Key, body)
    A->>A: authenticate · idempotency check · map + validate
    A->>D: TX: insert referral (new case UUID), operation (encrypted payload), audit
    A-->>O: 202 {operation_id, referral_ref, queued}
    W->>D: TX: claim (SKIP LOCKED) → sending, lease
    W->>P: POST /tokens (only if needed)
    W->>P: POST /cases {data.id = UUID}
    P-->>W: 201/204
    W->>D: TX: step = refer, linkage = case_created, attempt row
    W->>P: POST /cases/UUID/referrals
    P-->>W: 200
    W->>D: TX: step = fetch_display_id, linkage = referred
    W->>P: GET /cases/UUID?fields=case_id_display
    W->>D: TX: delivered, payload = NULL, audit
    W-->>O: (optional) signed callback
    O->>A: GET /operations/{id}
    A-->>O: Delivered + display ID
```

### 9.2 Lost response and reconciliation

```mermaid
sequenceDiagram
    participant W as Worker
    participant D as PostgreSQL
    participant P as Primero
    W->>P: POST /cases {data.id = U}
    Note right of P: committed, response lost
    P--xW: ReadTimeout
    W->>D: TX: unresolved (uncertain), attempt row
    W->>P: GET /cases/U
    P-->>W: 200 (our reference present)
    W->>D: TX: step = refer, reconciled audit
    W->>P: POST /cases/U/referrals
```

### 9.3 Operation state machine

```mermaid
stateDiagram-v2
    [*] --> queued: accepted at intake
    queued --> sending: claimed
    retry_wait --> sending: due and claimed
    sending --> sending: step succeeded, next step
    sending --> delivered: last step done
    sending --> retry_wait: transient failure, attempts left
    sending --> failed: transient failure, no attempts left
    sending --> needs_action: permanent / config / unmapped
    sending --> unresolved: uncertain outcome or expired lease
    unresolved --> sending: reconciliation says resend or continue
    unresolved --> delivered: reconciliation finds work complete
    failed --> queued: operator retry (after reconciliation), or automatic re-queue when an outage ends
    needs_action --> queued: operator re-validate (config fix)
    queued --> cancelled: operator cancel
    retry_wait --> cancelled: operator cancel (before case created)
    delivered --> [*]
    cancelled --> [*]
```

Referral linkage: `pending → case_created → referred`, with `unresolved` as a side state while reconciliation is pending.

### 9.4 Transaction boundaries

| Moment | Transaction contents | Rule |
|---|---|---|
| Intake | Referral + operation + audit | All or nothing; the response is sent only after commit |
| Claim | `UPDATE … SET status = 'sending', lease_owner, lease_until, attempt_count + 1` for the claimed rows | Committed **before** any HTTP call |
| After each successful step | Step, linkage, attempt row, audit | Committed immediately, so a crash after a step never repeats it |
| Final outcome | Status, timestamps, payload nulled, audit | Guarded by `WHERE id = :id AND lease_owner = :me AND status = 'sending'` |
| HTTP calls | None | **No DB transaction is ever held open across an HTTP call** |

If the guarded update affects zero rows, the lease was lost (the sweeper moved the operation to `unresolved`). The worker records an `attempt` row with outcome `uncertain` and stops; reconciliation takes over.

---

## 10. Error handling, retries and outage recovery

### 10.1 Exception hierarchy (`client/errors.py`)

```
PrimeroError
├── TransientError          # retry on schedule
│   ├── ConnectFailed       # DNS, refused, TLS handshake before request sent
│   ├── ServerUnavailable   # 502, 503, 504
│   └── RateLimited         # 429 (respects Retry-After if present)
├── PermanentError          # never retried automatically
│   ├── BadRequest          # 400
│   ├── Forbidden           # 403
│   ├── NotFound            # 404 on refer/patch
│   └── Unprocessable       # 422 (carries field name)
├── AuthError               # 401 after one re-login
├── ConflictError           # 409 on create → reconcile
└── UncertainError          # ReadTimeout / connection reset after body sent / 500 on create/refer/patch
```

### 10.2 Classification and action

| Condition | Class | Operation result | Agent sees |
|---|---|---|---|
| Connect failure, 502/503/504, 429 | Transient | Counts toward the circuit breaker. If the circuit stays closed: `retry_wait`, with the next attempt after 1, 5, 30 and 120 min (`retries_used` + 1); after the last → `failed` + alert. If the circuit opens: the operation waits with no retry consumed (§10.4) | Queued, then Failed only if Primero is otherwise working |
| 400, 403, 404, 422 | Permanent | `needs_action` with code and field | Needs Action |
| 401 twice | Auth | Operation back to `queued` (attempt not counted); `auth_pause` set; alert | Queued |
| 409 on create | Conflict | Reconcile | Sending / Needs Action |
| Timeout after send, 500 | Uncertain | `unresolved` → reconcile | Needs Action until resolved |
| Mapping/config invalid at send time | Config | `needs_action: config_*`; drift block (§8.4.5) if systemic | Needs Action |
| Unexpected Python exception | Treated as uncertain if raised after an HTTP call started, otherwise transient | Logged with traceback (no data); alert if repeated | n/a |

Retries and outages are handled in two layers, described in §10.4.

### 10.3 Needs Action codes

| Code | Meaning | Fix |
|---|---|---|
| `validation_<field>` | Primero 422 on a field | Correct in OPENCHS, resubmit (new operation) |
| `unmapped_value` | Value has no code-table row | Add the row in the mapping (reviewed), then re-validate |
| `config_missing_target` | A required target (e.g. ABR or narrative field) is not configured | Configure, redeploy, re-validate |
| `referral_refused` | Case created, refer step refused (e.g. recipient) | Fix the recipient in the mapping, retry (resumes at `refer`) |
| `uuid_conflict` | 409, but the existing case is not ours | Investigate with Primero; operator action |
| `forbidden` | 403 | Role/permission fix in Primero, then retry |
| `not_found` | 404 on refer/patch | Investigate linkage; operator action |

### 10.4 Retry model

The gateway separates two kinds of trouble, because they need opposite handling:

- **An operation fails while Primero is otherwise working** (for example one request times out or receives a 503). That operation is retried on its own schedule.
- **Primero, or the network to it, is down.** Every operation would fail the same way, so sending individual retries only burns their budgets and ends with good referrals marked Failed. The gateway instead stops sending altogether, waits, probes, and resumes when Primero is back.

#### Layer 1: Per-operation retries

| Item | Rule |
|---|---|
| Trigger | Transient failure while the circuit is closed |
| Schedule | Retry after 1, 5, 30 and 120 minutes (mapping file `retry.intervals_minutes`), measured from the failed attempt |
| Budget | `retries_used` counts these failures. After the last interval → `failed`, alert, payload kept |
| Rate limiting | A 429 with `Retry-After` uses that delay instead of the schedule, without consuming budget |
| Uncertain outcomes | Never retried blindly. Reconciliation runs first (§8.7), on the same schedule if the check itself fails |
| Permanent errors | Not retried (`needs_action`) |

#### Layer 2: Circuit breaker for outages

The circuit is a gateway-wide state held in `primero_gateway_state`:

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: PRIMERO_CIRCUIT_THRESHOLD consecutive transient failures (any operations)
    open --> half_open: probe succeeds (GET /forms?per=1)
    open --> open: probe fails (next probe after a doubled delay, capped)
    half_open --> closed: first real operation succeeds → OutageRecovery
    half_open --> open: first real operation fails transiently
```

| State | Behaviour |
|---|---|
| **closed** | Normal operation; per-operation retries apply |
| **open** | Workers claim nothing. Operations stay `queued` or `retry_wait`; **no retries are consumed and nothing is marked failed**. `CircuitProbe` checks Primero after `PRIMERO_CIRCUIT_COOLDOWN_SECONDS`, doubling the delay up to `PRIMERO_CIRCUIT_PROBE_MAX_SECONDS` (default 60 s → 15 min), **with no time limit**. Intake continues normally: OPENCHS still receives 202 and the agent sees "Queued" |
| **half-open** | One worker sends one real operation. Success closes the circuit; a transient failure re-opens it |

A success of any operation resets the consecutive-failure counter. Authentication failures use their own pause (`auth_pause`, §10.2), handled the same way: nothing is consumed while paused.

### 10.5 Outage scenarios

| What is down | What happens | What prevents data loss | Recovery |
|---|---|---|---|
| **Primero** (or the network path to it) | Circuit opens; intake continues; operations wait | Every operation is committed to PostgreSQL before 202 is returned; the payload is kept encrypted until delivered | Probe succeeds → half-open → closed → backlog drains in order (§10.6) |
| **Primero is slow / partially failing** | Timeouts become uncertain outcomes; repeated transient failures open the circuit | Reconciliation before any resend; deterministic case UUID | As above; reconciliation resolves the uncertain ones |
| **Primero authentication** (login refused) | One re-login, then `auth_pause`; alert | Operations wait without consuming retries | Operator fixes the credentials or the account; clears the pause |
| **Gateway web process** | OPENCHS cannot submit (connection error or 5xx) | OPENCHS keeps the referral in its own outbox and resubmits with the **same** `Idempotency-Key` (§10.8); the gateway never returns 202 without a commit | Resubmission produces exactly one operation, even if the first attempt had actually been stored |
| **Gateway worker** | Operations accumulate as `queued`; `worker_down` alert | Queue is in the database | Worker restarts and claims the backlog; expired leases → `unresolved` → reconcile |
| **Gateway database** | API returns 503 (`not_ready`); the worker stops claiming and reconnects with back-off | Nothing is acknowledged that is not committed. If an HTTP call to Primero succeeded but recording the step failed, the step is repeated only after reconciliation (lease expiry → `unresolved`) | DB back → normal processing |
| **Gateway host restored from backup** | Operations accepted after the backup point are missing from the gateway | OPENCHS still holds its pending referrals and resubmits those whose status query returns 404. The deterministic UUID means a referral already created in Primero returns 409 and is reconciled, not duplicated | Resubmission, then "Verify deliveries since…" (§10.7) |
| **OPENCHS** (receiving status) | Callbacks fail | Callback outbox keeps the notifications; polling and `changed_since` always have the current status | Outbox delivers in order when OPENCHS returns; OPENCHS can catch up with `changed_since` |
| **Long outage (days)** | Circuit stays open; probes every 15 min at most | Payloads are never purged while undelivered | Escalating alerts (`circuit_open` at 15 min, 4 h and 24 h; `undelivered_aging` at 1, 3 and 7 days); delivery resumes automatically |

### 10.6 Recovery and backlog drain

When the circuit closes, `OutageRecovery` runs once, in one transaction:

1. Close the `primero_outage` record (duration and failures seen).
2. Set `retries_used = 0` for every operation in `retry_wait`, so each has its full budget again.
3. Re-queue operations that went to `failed` with error class `transient` while the outage was developing (`failed_at` between the first failure of the streak and the close time). Each is audited as `requeued_after_outage`.
4. Open an informational `backlog_draining` alert with the count.

The backlog is then delivered:

- **in order:** by `next_attempt_at`, then `seq`. Per-referral ordering still holds (a create always before its updates);
- **at a controlled rate:** at most `PRIMERO_DRAIN_RATE_PER_MINUTE` operations per minute across all workers (a token bucket in `primero_gateway_state`), so a recovering Primero is not flooded;
- **safely:** every operation that was `sending` when the outage hit is already `unresolved`, and goes through reconciliation before anything is resent (in `assisted` mode, after an operator resolves it, §8.7).

If the automatic re-queue was not enough (for example the outage outlived the retry budget of operations that failed for another reason), `primero_ops retry --status failed --reason primero_recovered [--since ISO] [--dry-run]` re-queues them in `seq` order with the same checks as Retry now.

### 10.7 Post-incident verification

After a serious incident on either side (for example Primero restored from a backup), an operator can run **Verify deliveries since…** for a time window. The gateway reads each case UUID delivered in that window (`GET /cases/{uuid}`, fields `id` only):

- **Present:** nothing to do.
- **Missing:** a new `create_referral` operation is queued for that referral from a re-supplied payload. OPENCHS resubmits on request, because delivered payloads are not kept. It uses the same deterministic UUID, so it cannot duplicate.

The results are recorded in the audit trail and summarised to the operator.

Implementation (`services/verification.py`, `primero_ops verify-since <ISO datetime>`): for create-referral operations delivered at or after the time, it reads `GET /cases/{uuid}` (fields `id`) and `list_referrals`, and compares the referral with the recipient and service of the current mapping. It is read-only toward Primero and re-queues nothing, because the payload of a delivered operation is not kept; the recovery stays "OPENCHS resubmits". Each mismatch (`case_missing`, `referral_missing`) is written as a `verification_mismatch` audit event by the operator with reason code `verify_case_missing` or `verify_referral_missing`; a read that fails is reported as `check_failed` and not audited. `--dry-run` skips the audit events. The command exits non-zero when it finds a mismatch or cannot check an operation.

### 10.8 Obligations on OPENCHS as the calling system

Data can only be protected end to end if the calling side also keeps what it has not yet handed over. The interface contract therefore requires OPENCHS to:

| Situation | Required behaviour |
|---|---|
| Before calling the gateway | Store the referral request and its `Idempotency-Key` locally, in an outbox, in the same transaction that records the agent's confirmation |
| Connection error, timeout, 5xx, 503 | Resend the **same request with the same key**: after 30 s, 1, 5 and 15 minutes, then every 15 minutes until accepted. Show the agent "Waiting to send" |
| 429 | Wait for `Retry-After`, then resend |
| 409 `operation_in_progress` | Resend after a short delay |
| 202 or 200 | Store `operation_id` and `referral_ref`; remove the request from its outbox |
| 4xx validation errors | Do not resend; show the field errors to the agent |
| Before the Refer screen is used | Optionally call `POST /referrals/validate` to surface mapping problems without sending anything |
| Status | Poll `GET /operations/{id}` (back-off while Queued), or rely on the callback, and use `changed_since` after its own downtime |
| 404 on a status query for an accepted referral | Resubmit the original request (same key) and alert, because the gateway lost it (restore case, §10.5) |

---

## 11. Concurrency and consistency

### 11.1 Guarantees

| Hazard | Guarantee | Mechanism |
|---|---|---|
| Double-click / refresh / client retry | One operation | Unique (`client_id`, `idempotency_key`) + fingerprint |
| Two concurrent intake requests with the same key | One operation | `IntegrityError` → re-read and return the winner |
| Two workers, same operation | One sender | `FOR UPDATE SKIP LOCKED` claim + lease + guarded completion |
| Worker crash mid-call | No blind resend | Lease expiry → `unresolved` → reconcile |
| Lost response on create | One case | Same UUID → 409 or GET check |
| Retried PATCH | No duplicate subform rows | Gateway `unique_id` per row |
| Update overtaking its create | Ordered | Claim only when earlier same-referral operations are terminal |

### 11.2 Claim and lease

```sql
-- Claim (single statement, inside a short transaction)
WITH due AS (
  SELECT o.id FROM primero_operation o
  WHERE o.status IN ('queued','retry_wait')
    AND o.next_attempt_at <= now()
    AND NOT EXISTS (
      SELECT 1 FROM primero_operation p
      WHERE p.referral_id = o.referral_id AND p.seq < o.seq
        AND p.status NOT IN ('delivered','cancelled'))
  ORDER BY o.next_attempt_at, o.seq
  LIMIT :batch
  FOR UPDATE SKIP LOCKED)
UPDATE primero_operation o
SET status = 'sending', lease_owner = :worker, lease_until = now() + (:lease_s || ' seconds')::interval,
    attempt_count = o.attempt_count + 1, updated_at = now()
FROM due WHERE o.id = due.id
RETURNING o.*;
```

- **Lease length:** `PRIMERO_LEASE_SECONDS` (default 300). This must exceed the worst-case processing time of one operation (4 calls × (5 s + 30 s) = 140 s, plus a re-login).
- **Completion:** `UPDATE … WHERE id = :id AND lease_owner = :worker AND status = 'sending'`.

### 11.3 Ordering rule

An operation that follows a `failed` or `needs_action` operation of the same referral stays blocked until that earlier operation is resolved or cancelled. An update to a case that was never created must not be attempted. The admin shows these as "blocked by earlier operation".

### 11.4 Clocks

All due times, leases and ordering use the database clock (`now()`), never worker clocks.

---

## 12. Configuration specification

### 12.1 Tiers

| Tier | Content | Storage | Change process |
|---|---|---|---|
| 1. Secrets | Primero integration password, payload encryption keys, callback secret, alert webhook secret, DB password, Django secret key | Secret store or root-only environment file on the host, per environment | Operations procedure (rotation commands, §16.5). Never in Git, admin, logs or API responses |
| 2. Deployment settings | URLs, timeouts, worker sizing, retention, alert recipients, feature switches | Environment variables | Deployment change; visible read-only on the status page |
| 3. Business configuration | Field rules, code tables, services and recipients, profiles, update types, retry intervals, deny-lists | `primero/config/lesotho.mapping.yaml` in Git | Pull request with review (code-table rows also need Ministry approval recorded in the file), then redeploy. No code change |

### 12.2 Environment variables

| Variable | Tier | Default | Required | Meaning |
|---|---|---|---|---|
| `PRIMERO_BASE_URL` | 2 | n/a | yes | e.g. `https://<lesotho-instance>/api/v2` |
| `PRIMERO_USERNAME` | 2 | n/a | yes | Integration account |
| `PRIMERO_PASSWORD` | **1** | n/a | yes | |
| `PRIMERO_CA_BUNDLE` | 2 | system | no | Custom CA path |
| `PRIMERO_CONNECT_TIMEOUT` / `PRIMERO_READ_TIMEOUT` | 2 | 5 / 30 s | no | |
| `PRIMERO_TOKEN_RENEW_MARGIN` | 2 | 600 s | no | Renew when less than this remains |
| `PRIMERO_MAPPING_FILE` | 2 | `primero/config/lesotho.mapping.yaml` | no | |
| `PRIMERO_PAYLOAD_KEYS` | **1** | n/a | yes | Comma-separated `id:fernet_key`; the first is used for encryption |
| `PRIMERO_WORKER_BATCH` | 2 | 5 | no | |
| `PRIMERO_WORKER_POLL_SECONDS` | 2 | 2 | no | |
| `PRIMERO_LEASE_SECONDS` | 2 | 300 | no | |
| `PRIMERO_CIRCUIT_THRESHOLD` / `PRIMERO_CIRCUIT_COOLDOWN_SECONDS` | 2 | 5 / 60 | no | Consecutive transient failures that open the circuit; delay before the first probe |
| `PRIMERO_CIRCUIT_PROBE_MAX_SECONDS` | 2 | 900 | no | Longest gap between probes during a long outage |
| `PRIMERO_DRAIN_RATE_PER_MINUTE` | 2 | 30 | no | Maximum operations sent per minute while a backlog drains after an outage |
| `PRIMERO_UUID_NAMESPACE` | 2 | n/a | yes | Fixed UUID namespace per environment for deterministic case UUIDs; never changed once in use |
| `PRIMERO_UNDELIVERED_ALERT_DAYS` | 2 | 1, 3, 7 | no | Escalating alert thresholds for undelivered work |
| `PRIMERO_CALLBACK_RETRY_MINUTES` / `PRIMERO_CALLBACK_WINDOW_HOURS` | 2 | 1,5,15,60 / 72 | no | Callback retry schedule (hourly after the list) and how long notifications are kept |
| `PRIMERO_RECONCILE_MODE` | 2 | `automatic` | no | `automatic`: the worker reads Primero to reconcile uncertain steps. `assisted`: the worker never claims `unresolved` operations; operators resolve them (§8.7). Any other value stops start-up |
| `PRIMERO_DRIFT_CHECK_MINUTES` | 2 | 60 | no | Minutes between drift checks by the worker (§8.4.5); 0 disables the scheduled check |
| `PRIMERO_RETENTION_DAYS` | 2 | 730 | no | Metadata and audit |
| `PRIMERO_ALERT_EMAILS` | 2 | empty | yes in prod | Comma-separated; empty: e-mail notifications off |
| `PRIMERO_ALERT_WEBHOOK_URL` | 1 | empty | no | Webhook that receives alerts as JSON; empty: off |
| `PRIMERO_ALERT_WEBHOOK_SECRET` | **1** | empty | with webhook | Signs the webhook body: header `X-Gateway-Signature: t=<unix>,v1=<HMAC-SHA256(secret, t + "." + body)>` (as §6.4). Shown only as set / not set |
| `PRIMERO_ALERT_WEBHOOK_TIMEOUT` | 2 | 5 s | no | Webhook timeout; TLS verification is always on |
| `PRIMERO_ALERT_ENVIRONMENT` / `PRIMERO_ALERT_ADMIN_URL` | 2 | `gateway` / empty | no | Environment name and public base URL used for the admin link in notifications |
| `PRIMERO_ALERT_EVAL_SECONDS` / `PRIMERO_ALERT_RENOTIFY_MINUTES` | 2 | 60 s / 60 | no | Evaluator interval (0 disables it) and re-notify interval for an open alert |
| `PRIMERO_UNRESOLVED_STUCK_MINUTES` / `PRIMERO_NEEDS_ACTION_BACKLOG_HOURS` / `PRIMERO_QUEUE_STALLED_MINUTES` | 2 | 30 / 4 / 10 | no | Thresholds of the §14.4 rules of the same names |
| `PRIMERO_CIRCUIT_ALERT_MINUTES` / `PRIMERO_CIRCUIT_ESCALATE_HOURS` | 2 | 15 / 4,24 | no | Circuit open this long before the first notice; later escalations |
| `PRIMERO_CALLBACK_BACKLOG_MINUTES` | 2 | 60 | no | Age of the oldest pending callback that raises `callback_backlog` |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` (**1**), `DEFAULT_FROM_EMAIL` | 2 | localhost / 25 / off | for e-mail | Django SMTP settings used for alert e-mail |
| `PRIMERO_CALLBACK_URL` | 2 | n/a | no | Enables §6.4 |
| `PRIMERO_CALLBACK_SECRET` | **1** | n/a | if callback | |
| `PRIMERO_API_THROTTLE` | 2 | `60/min` | no | Per client |
| `REDIS_URL` | 2 (1 if it carries a password) | empty | yes in prod | Shared cache for the rate-limit counters. Empty: per-process counters (single-process development only) |
| `PRIMERO_MOCK_ENABLED` | 2 | false | no | Dev/test only; refused when `DEBUG=False` |
| `PRIMERO_TRUSTED_PROXY_IPS` | 2 | empty | no | Reverse proxies whose `X-Real-IP` is trusted for the client IP allow-list |
| `PRIMERO_HEARTBEAT_STALE_SECONDS` | 2 | 120 | no | Worker heartbeat age after which health reports the worker as stale |

Settings are read once into a frozen `PrimeroSettings` dataclass (`primero/settings.py`). Invalid or missing required values make `primero_check` fail and put the API into the 503 `not_ready` state.

### 12.3 Mapping file schema (summary)

| Key | Content |
|---|---|
| `version` | Semantic version string |
| `approval` | `{ministry_reference, approved_on, approved_by}`; must be filled for production (checked when `DEBUG=False`) |
| `module_id` | `primeromodule-cp` |
| `profiles` | `standard` and `emergency`: lists of gateway-required targets |
| `case_rules` | List of rules (§8.4.1) |
| `lookups` | Named code tables. Each is either an inline dict `{source_id: {primero_id, expected_label, approved}}` or a path to a CSV file relative to the mapping file. CSV header: `openchs_code,openchs_label,primero_id,expected_label,approved` (`openchs_label` is for humans; `approved` accepts yes/no/true/false/1/0, any case; UTF-8, Excel-saved files are fine). A row with a blank `primero_id` is a known code that is still unmapped: it is kept in the sheet but left out of the loaded table, so a referral carrying it is held |
| `services` | `{code: {label, service_type, transitioned_to, active}}` |
| `referral` | Notes template (non-sensitive) |
| `consent` | Target fields for consent for services, disclosure and lawful basis. The consent rules themselves (§8.4.3) are fixed in code |
| `reference_target` | Primero field that carries the OPENCHS case ID; reconciliation uses it to recognise our case |
| `update_types` | Enable flags and rules per type |
| `protected_targets` | Fields updates may never write |
| `never_send` | Deny-list paths |
| `retry` | `intervals_minutes: [1, 5, 30, 120]` |
| `flags` | Feature switches, e.g. `supporting_material_indicator: false` |

Appendix B has a full example.

### 12.4 Configuration status page (instead of an `.env` editing UI)

**Why not an `.env` editing UI.** Editing environment settings from the web would:
- give the web process write access to secrets, so a single compromised admin session would hand over the Primero credentials (and therefore access to child-protection records) and the encryption keys;
- still require a process restart to take effect;
- bypass review for changes that can silently stop referrals (a wrong URL or flag).

Mapping changes are safeguarding decisions that need review, not a form. The cost is high and the benefit small, because these settings change rarely.

**What we build instead:** a read-only admin page (`/admin/primero/status/`) for `primero-operators`:

| Panel | Shows |
|---|---|
| Mapping | Version, hash, load time, schema/semantic validation result, approval reference |
| Settings | Each Tier 2 setting's value. Tier 1 secrets show only "set / not set" |
| Primero connection | "Test connection" button → login + `GET /forms`; shows success/failure, error class, latency. No data |
| Drift | Last drift check time and result |
| Worker | Heartbeats, versions, last claim time |
| Queue | Counts by status, oldest due item, unresolved count, open alerts |

A second read-only page, `/admin/primero/mapping/`, shows the active mapping in detail (lookup tables, approval, services, live label status from the last drift result; §8.10). Both pages are linked from the admin index, and the status page links to the mapping page.

---

## 13. Security design

### 13.1 Threats and mitigations

| Threat | Mitigation |
|---|---|
| Someone other than OPENCHS calls the API | Hashed client keys, IP allow-list (nginx + per key), TLS, throttling |
| Key leakage | Keys shown once at creation; hashed at rest; rotation and revocation command; `last_used_at` monitoring |
| Replay / duplicate submissions | Idempotency keys + fingerprint |
| Interception to/from Primero | TLS 1.2+, verified certificates, no override switch |
| Gateway account misuse in Primero | Dedicated least-privilege role: create, write approved forms, refer, read own records; no search, export, approval or admin |
| Data exposure at rest | Only the mapped payload is stored, Fernet-encrypted, deleted on completion; encrypted backups |
| Data exposure in logs / errors | Redacting filter; no body logging; Primero error `message` dropped; API errors carry field paths, not values |
| Tampering with history | Hash-chained audit; DB role without UPDATE/DELETE on audit |
| Operator abuse | Group-restricted admin behind nginx protection; no payload viewer; every view and action audited |
| Wrong data on a child's case | Reviewed code tables with expected labels; drift check; no guessing; deny-lists; protected targets |
| Misconfiguration in production | `primero_check` gate at deploy; `approval` required when `DEBUG=False`; mock refused in production |
| Dependency vulnerabilities | Pinned `requirements/primero.txt`; `pip-audit` in CI |

### 13.2 Cryptography

| Use | Algorithm | Key handling |
|---|---|---|
| Payload at rest | Fernet (AES-128-CBC + HMAC-SHA256) via `MultiFernet` | `PRIMERO_PAYLOAD_KEYS`; rotation adds a new first key; `primero_rotate_keys` re-encrypts pending payloads; old keys are removed once none reference them |
| Client keys | SHA-256 of 256-bit random secret, constant-time compare | Generated by `primero_client_key create`; shown once |
| Callback signature | HMAC-SHA256 with timestamp | `PRIMERO_CALLBACK_SECRET` |
| Audit chain | SHA-256 | n/a |

### 13.3 Database roles

| Role | Grants |
|---|---|
| `gateway_app` | DML on `primero_*` tables **except** UPDATE/DELETE on `primero_audit_event` |
| `gateway_migrate` | DDL (used only by migrations at deploy) |
| `gateway_maint` | DELETE on audit (purge job only, run as a separate command with this role) |

---

## 14. Observability

### 14.1 Logs

- JSON lines to stdout.
- **Fields:** `ts`, `level`, `logger`, `msg`, `request_id`, `operation_id`, `referral_ref`, `worker_id`, `step`, `http_status`, `error_class`, `duration_ms`.
- **Never logged:** names, narrative, ABR, phone numbers, payloads, tokens.
- INFO for lifecycle events, WARNING for retries, ERROR for failures and alerts.

### 14.2 Metrics

These are available on the status page and, optionally, as a Prometheus endpoint at `/api/primero/v1/metrics` (allow-listed):

| Metric | Type |
|---|---|
| `primero_operations_total{type,status}` | counter |
| `primero_attempts_total{step,outcome}` | counter |
| `primero_queue_depth{status}` | gauge |
| `primero_oldest_due_seconds` | gauge |
| `primero_unresolved` | gauge |
| `primero_http_duration_seconds{call}` | histogram |
| `primero_token_renewals_total` | counter |
| `primero_circuit_state` | gauge |
| `primero_worker_last_heartbeat_seconds` | gauge |
| `primero_audit_dropped_keys_total` | counter |

### 14.3 Health

The `/health` live and ready probes are defined in §6.3. `primero_check` is the deep check for deployments.

### 14.4 Alert rules

All thresholds are configurable. Every alert is de-duplicated per `dedup_key` and re-notified at most hourly while open. Alerts contain **no case content**: only counts, IDs and codes.

| Alert | Condition |
|---|---|
| `operation_failed` | Any operation enters `failed` |
| `unresolved_stuck` | `unresolved` for more than 30 min |
| `needs_action_backlog` | More than 0 `needs_action` older than 4 h |
| `queue_stalled` | Oldest due item older than 10 min while the circuit is closed |
| `worker_down` | No heartbeat for 2 min |
| `auth_failure` | `auth_pause` set |
| `circuit_open` | Circuit open for longer than 15 min; escalated again at 4 h and 24 h |
| `undelivered_aging` | Any undelivered operation older than each `PRIMERO_UNDELIVERED_ALERT_DAYS` threshold |
| `callback_backlog` | Callback outbox holds notifications older than 1 h (OPENCHS unreachable) |
| `backlog_draining` | Informational: an outage ended and *n* operations are queued for delivery |
| `config_drift` | Drift check failed |
| `audit_chain_broken` | Verify job fails |

**Implementation notes (alerts).** Notifications go out when an alert opens (after the transaction commits) and when the evaluator finds an open alert not notified for `PRIMERO_ALERT_RENOTIFY_MINUTES`. `last_notified_at` is set only when at least one channel accepted the message; if all fail, the next evaluation retries. No resolution notice is sent. `circuit_open` is notified only after `PRIMERO_CIRCUIT_ALERT_MINUTES`; the 4 h and 24 h escalations are separate alerts (`circuit_open:4h`, `circuit_open:24h`). `worker_down` is raised per stale heartbeat row by a surviving worker; rows older than 24 h are purged. `operation_failed`, `needs_action` and `config_drift` are raised where they happen; per-operation alerts are resolved by the evaluator once the operation leaves that status. `backlog_draining` and `audit_chain_broken` are not evaluated yet.

---

## 15. Performance and capacity

| Item | Estimate / limit | Design consequence |
|---|---|---|
| Referral volume | Tens per day, peaks of a few per minute | One worker is sufficient; two for availability |
| Calls per referral | 3 (create, refer, read-back) + login per hour per worker | Negligible load on Primero |
| Worst-case processing time per operation | about 140 s | Lease 300 s |
| Intake latency | Under 300 ms (DB insert + mapping; no external call) | Agent gets an immediate response |
| Backlog recovery after a long outage | Drained in order at `PRIMERO_DRAIN_RATE_PER_MINUTE` (default 30/min, i.e. 1,800 per hour) | Far above the expected backlog of a multi-day outage; the rate protects a recovering Primero |
| Storage | Metadata of KBs per referral; payloads deleted | Small; retention bounds growth |

---

## 16. Deployment design

### 16.1 Services (Compose, Lesotho deployment)

| Service | Image / command | Notes |
|---|---|---|
| `backend` | Gateway image; `gunicorn gateway.wsgi` | Runs the migrations on start |
| `primero_worker` | Same image; `python manage.py primero_worker` | `restart: unless-stopped`; `stop_grace_period: 60s`; `SKIP_MIGRATIONS=1` |
| `db` | `postgres:16-alpine` | encrypted volume; backups |
| `redis` | `redis:7.4-alpine`, no persistence, 64 MB cap | Rate-limit counters only; port not published |
| `nginx` | `nginx:alpine` | TLS, allow-lists, body limit, admin protection |

### 16.2 nginx (excerpt)

```nginx
location /api/primero/ {
    allow <openchs-server-ip>;
    allow <monitoring-ip>;
    deny all;
    client_max_body_size 256k;
    proxy_pass http://backend;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Request-ID $request_id;
}
location /admin/ {
    allow <operator-network>;
    deny all;
    proxy_pass http://backend;
}
```

### 16.3 Project files outside the `primero/` app

| File | Content |
|---|---|
| `gateway/settings.py` | Environment-driven settings, the `PRIMERO` settings block, security headers, logging (redacting filter added with #43) |
| `gateway/urls.py` | `api/primero/v1/`, admin, and the mock Primero API only when `PRIMERO_MOCK_ENABLED` (refused unless `DEBUG`) |
| `requirements/base.txt`, `requirements/dev.txt` | Pinned runtime and test dependencies |
| `Dockerfile`, `entrypoint.sh` | Non-root image; database wait; migrations skipped when `SKIP_MIGRATIONS=1` |
| `docker-compose.yml` | Local stack: `db`, `backend`, `primero_worker` |
| `.env.example` | The variables, with placeholder values only |
| nginx configuration (deployment) | §16.2 |

### 16.4 Release procedure

1. Build the image (`REQUIREMENTS=base.txt`).
2. Run `primero_mapping check` against the new image (mapping file and code tables valid).
3. Deploy `backend`, which runs the migrations.
4. Deploy `primero_worker`.
5. Run `primero_check --all` (DB, login, drift, heartbeat, audit chain).
6. Run a smoke test with a synthetic referral (non-production only).

**Rollback:** redeploy the previous image. Migrations are additive within a release, so the schema stays compatible.

### 16.5 Operational procedures (implemented as commands)

| Procedure | Command |
|---|---|
| Create, rotate or revoke the OPENCHS client key | `primero_client_key create|rotate|revoke --name …` |
| Rotate payload encryption key | Add the new key first in `PRIMERO_PAYLOAD_KEYS` → restart → `primero_rotate_keys` → remove the old key (command not built yet) |
| Rotate the Primero password | Update the secret → restart the worker and backend (the token provider logs in again) |
| Verify audit integrity | `primero_check --audit` |
| Check readiness, including the drift check | `primero_check --all` |
| Create an operator login for the admin | `primero_operator <username>` (prints a one-time password) |
| Inspect a Primero instance and draft mapping rows | `primero_discover --out report.md` |
| Validate or show the mapping, export a code worksheet | `primero_mapping check\|show TABLE\|worksheet TABLE --out F [--codes JSON]` |
| Find every mapping mismatch for OPENCHS cases without sending | `scripts/openchs_send_referral.py --check <case ids>` (calls `POST /referrals/validate`) |
| Retention | `primero_purge` (scheduled), using the `gateway_maint` role (not built yet) |
| Bulk retry after an outage or fix | `primero_ops retry --status failed\|needs_action [--code C] [--since ISO] --reason R [--dry-run]` |
| Re-check Needs Action operations after a mapping fix | `primero_ops revalidate --reason config_fixed [--code C] [--dry-run]` (recipient and service only; data problems are resubmitted from OPENCHS, §8.10) |
| Post-incident verification | `primero_ops verify-since <ISO datetime> [--dry-run]` (§10.7) |

---

## 17. Test design

### 17.1 Levels

| Level | Tooling | Runs | Evidence label |
|---|---|---|---|
| Unit | Django `TestCase` / pytest | Every commit (CI) | Level 1 |
| Contract (gateway ↔ mock Primero) | Mock app with fault scenarios | Every commit (CI) | Level 2 |
| Concurrency | Real Postgres in CI, multi-process tests | Every commit | Level 2 |
| Security | Automated negatives + log inspection | CI + test environment | Level 2 / 3 |
| Lesotho verification | Scripted runs against the Lesotho test instance with the integration account | Once Lesotho access is available | **Level 3** |
| Migrations and checks | `makemigrations --check` and `manage.py check` in CI | Every commit | n/a |

### 17.2 Mock Primero scenarios

Selected per request with the `X-Mock-Scenario` header in contract tests:

| Scenario | Behaviour |
|---|---|
| `ok_204` / `ok_201` | Create returns 204 / 201 |
| `conflict_ours` / `conflict_foreign` | 409; GET returns our reference / a different one |
| `lost_after_commit` | Persists the case then drops the connection |
| `timeout_before_commit` | Sleeps past the read timeout without persisting |
| `token_expire_mid` | Token expires after N calls |
| `unauthorized_always` | 401 on every call |
| `unprocessable:<field>` | 422 naming a field |
| `forbidden` | 403 |
| `unavailable_n:<k>` | 503 for k calls, then OK |
| `down_for:<seconds>` | Every endpoint refuses connections (or returns 503) for a period, then recovers; simulates an outage of any length |
| `slow:<ms>` | Responses delayed; drives timeouts and uncertain outcomes |
| `rate_limited` | 429 with `Retry-After` |
| `referral_refused` | Create OK, refer 422 |
| `lookup_label_changed` | Lookups return a changed label (drift test) |

### 17.3 Key test cases

| Area | Cases |
|---|---|
| Mapping | Every rule; missing required → issue, never a default; unmapped code → issue; anonymous reporter strips reporter fields; deny-list violation raises; protected targets refused on update; name splitting edge cases (one word, three or more words, extra spaces); date formats (epoch, ISO, invalid, future); ABR structure; OPENCHS `0` treated as not recorded; CSV code tables (every validation error, Excel BOM/CRLF); hot reload on a YAML or CSV edit, and recovery after an invalid edit |
| Intake | Idempotent replay returns the same body; same key with a different body → 422; concurrent duplicates → one row; validation returns every issue at once; dry run (`/referrals/validate`) stores and sends nothing; inactive service → 422; withdrawn consent on Send Update → 422; error envelope for every status, including unknown `/api/` paths; auth and IP negatives; throttling |
| Worker | Each step transition; retry schedule exactness; exhaustion → failed + alert; 422 → needs_action without retry; 401 → one re-login then pause; circuit opens and closes; graceful shutdown |
| Duplicates | Lost response, conflict, crash after send (lease sweep), double worker, update before create, resubmission after a gateway database restore (deterministic UUID): **zero duplicate cases in all** |
| Outages | Primero down for longer than the whole retry schedule: the circuit opens, no retries are consumed, nothing reaches `failed`, and everything is delivered in order at the drain rate after recovery. Gateway web down: OPENCHS resubmits with the same key and one operation results. Worker down, then restarted. Database unavailable mid-operation: the step is not recorded → lease expiry → reconcile, no duplicate. OPENCHS callback receiver down: the outbox delivers after recovery; `changed_since` catch-up works |
| Audit | Chain verifies; tampered row detected; allow-list drops unknown keys; no sensitive values in any log line across the whole suite (log-capture assertion) |
| Security | TLS failure refuses; no `verify=False` anywhere (static check); admin actions need group membership; no payload exposure in admin |
| Data lifecycle | Payload nulled on delivery; purge respects retention and leaves a verifiable chain |

### 17.4 Lesotho verification script

These are confirmed and recorded as Level 3 evidence:
- login and renewal with the integration account;
- create with a client UUID (status code, body or no body);
- repeat create → 409;
- refer to a configured recipient;
- PATCH with subform `unique_id` merge behaviour;
- GET of own case allowed, GET of an unrelated case refused;
- writing an unpermitted field is ignored or refused;
- error body formats;
- TLS and network allow-listing;
- drift check against live configuration;
- 20 synthetic end-to-end referrals including outage simulation (worker stopped / network blocked) and lost-response simulation (proxy fault injection).

---

## 18. Assumptions and items to verify on the Lesotho API

The design relies on documented Primero API v2 behaviour that has not yet been observed on the Lesotho instance. Each assumption is confined to one component or one configuration entry, so a difference found during verification changes only that component.

| # | Assumption / item | Affected component |
|---|---|---|
| T-01 | Token request body and where the JWT is returned (response header or body); actual lifetime | Token provider (`client/auth.py`) |
| T-02 | `POST /cases` with a client-supplied `data.id`: accepted? Response 201 with body or 204 without? | Primero client, create call (`client/api.py`) |
| T-03 | Repeat create with the same UUID returns 409 | Create Referral executor, conflict path (§8.5) |
| T-04 | Referral request body fields (`transitioned_to`, `service`, `notes`, `consent_overridden`, any `type_of_referral`) | Mapping engine referral builder and the mapping file's `referral` section |
| T-05 | PATCH merges subform rows by `unique_id` instead of appending | `note_entry` transform; reconciliation of the `patch` step (§8.7) |
| T-06 | `GET /cases/{uuid}` permitted for records created by the integration account; refused for others | Reconciler; otherwise `PRIMERO_RECONCILE_MODE=assisted` |
| T-07 | Whether the API enforces form-required fields (`name_first`, `name_last`, `sex`, `age`) | `profiles.standard.required` in the mapping |
| T-08 | Target fields for ABR ID, narrative and the helpline reference; source-of-referral value | `case_rules` targets in the mapping |
| T-09 | Recipient user per service; referral vs transfer behaviour after acceptance | `services.*.transitioned_to` |
| T-10 | Error body format | HTTP layer error parsing (`client/http.py`) |
| T-11 | TLS chain and any network allow-listing | `PRIMERO_CA_BUNDLE`, infrastructure |
| T-12 | Live forms and lookups match the mapping (IDs and labels) | Drift check (§8.4.5) |

---

# Appendices

## Appendix A: Example payloads

All values are synthetic.

### A.1 Create Referral request

```http
POST /api/primero/v1/referrals
Authorization: Bearer ochs_ab12cd34_<secret>
Idempotency-Key: 6f1c2a0e-8a1d-4c3e-9b0e-2b7f0c1d9a11
Content-Type: application/json
```

```json
{
  "referral": {
    "openchs_referral_id": "R-000123",
    "service_code": "health_medical_service",
    "initiated_by": "agent.test01",
    "confirmed_at": "2000-01-01T10:00:00Z",
    "emergency": false,
    "partial": false,
    "reporter_anonymous": true,
    "supervisor_consulted": false,
    "abr_id": "",
    "consent": {"status": "given", "lawful_basis": "consent", "obtained_from": "child",
                "supervisor_authorised_by": null}
  },
  "case": {
    "id": "900001",
    "narrative": "Synthetic narrative for testing only.",
    "created_on": "946720800",
    "cat_id_1": "362263",
    "priority": "2",
    "incidence_when": "946720800",
    "clients": [{
      "contact_fullname": "Test Child Example",
      "contact_sex_id": "122",
      "contact_age": "12",
      "contact_location_id_1": "LS-DIST-01",
      "contact_location_id_2": "LS-CC-07"
    }],
    "perpetrators": [{"contact_sex_id": "121", "relationship_id": "301"}]
  }
}
```

### A.2 Mapped Primero create body (what the worker sends)

```json
{
  "data": {
    "id": "3b0e6a8e-2f6b-4c58-9a51-6d7f3e2c1a90",
    "module_id": "primeromodule-cp",
    "name_first": "Test",
    "name_middle": "Child",
    "name_last": "Example",
    "sex": "female",
    "age": 12,
    "estimated": true,
    "location_current": "<primero location code>",
    "protection_concerns": ["<approved primero id>"],
    "consent_for_services": true,
    "disclosure_other_orgs": true,
    "legitimate_basis": ["consent"],
    "other_org_reference_no": "900001",
    "notes_section": [{"unique_id": "c9d1…", "note_subject": "Helpline report", "note_text": "Synthetic narrative for testing only."}],
    "incident_details": [{"unique_id": "7a2e…", "perpetrator_sex": "male",
                          "cp_incident_perpetrator_relationship": "<approved id>"}]
  }
}
```

### A.3 Referral body

```json
{"data": {"transitioned_to": "<recipient user for health_medical_service>", "service": "health_medical_service",
          "notes": "Referred by Child Helpline 116 (ref LSR-01JD…)", "consent_overridden": false}}
```

## Appendix B: Mapping file example

```yaml
version: "lesotho-0.1.0"
module_id: primeromodule-cp
approval: {ministry_reference: null, approved_on: null, approved_by: null}

profiles:
  standard:  {required: [name_first, name_last, sex, age, notes_section, protection_concerns]}
  emergency: {required: [name_first, sex, notes_section]}

case_rules:
  - {target: name_first,  source: "case.clients[0].contact_fullname", transform: split_name.first}
  - {target: name_middle, source: "case.clients[0].contact_fullname", transform: split_name.middle}
  - {target: name_last,   source: "case.clients[0].contact_fullname", transform: split_name.last}
  - {target: sex,         source: "case.clients[0].contact_sex_id",   transform: "lookup:sex"}
  - {target: age,         source: "case.clients[0].contact_age",      transform: age_from_value}
  - {target: estimated,   source: "case.clients[0].contact_age",      transform: "constant:true"}
  - {target: date_of_birth, source: "case.clients[0].contact_dob",    transform: epoch_or_iso_to_date}
  - {target: location_current, source: "case.clients[0].contact_location_id_2", transform: "lookup:location"}
  - {target: protection_concerns, source: case.cat_id_1, transform: "multi_lookup:protection_concern"}
  - {target: notes_section, source: case.narrative, transform: "note_entry:Helpline report"}
  - {target: other_org_reference_no, source: case.id, transform: trim}
  - {target: telephone_current, source: "case.clients[0].contact_phone", transform: trim}
  - {target: reporter_phone_TBD, source: case.reporter_phone, transform: trim,
     when: "not referral.reporter_anonymous"}
  - {target: null, source: referral.abr_id, transform: digits_only}          # target to be agreed

lookups:
  # A table is an inline dict, or the path of a CSV worksheet next to this file.
  sex: lesotho/sex.csv
  protection_concern: lesotho/protection_concern.csv
  location:
    "LS-CC-07": {primero_id: "<location code>", expected_label: "<name>", approved: false}

services:
  health_medical_service: {label: Health and medical care, service_type: health_medical_service, transitioned_to: null, active: false}

referral:
  notes_template: "Referred by Child Helpline 116 (ref {referral_ref})"

consent: {services_target: consent_for_services, disclosure_target: disclosure_other_orgs,
          basis_target: legitimate_basis}
reference_target: other_org_reference_no

update_types:
  supplementary_information: {enabled: true}
  complete_partial: {enabled: true}
  correction: {enabled: true, requires_reason: true}
  re_referral: {enabled: true, requires_reason: true}

protected_targets: [status, workflow, owned_by, assigned_user_names, approval_status_case_plan,
                    approval_status_closure, referred_users, transferred_to_users]
never_send: [plan, case_plan, recordings, attachments, photos, documents, file_links, token]

retry: {intervals_minutes: [1, 5, 30, 120]}
flags: {supporting_material_indicator: false}
```

Example `lesotho/sex.csv` (a blank Primero column means known but unmapped; nothing is approved until the Ministry signs off):

```csv
openchs_code,openchs_label,primero_id,expected_label,approved
121,Male,male,Male,no
122,Female,female,Female,no
361947,Hermaphrodites,,,no
361948,Unknown,,,no
```

## Appendix C: Key SQL

```sql
-- Lease sweeper: expired leases become unresolved, never re-queued
UPDATE primero_operation
SET status = 'unresolved', lease_owner = NULL, lease_until = NULL,
    last_error_class = 'uncertain', updated_at = now()
WHERE status = 'sending' AND lease_until < now()
RETURNING id;

-- Guarded completion
UPDATE primero_operation
SET status = :new_status, step = :step, completed_at = CASE WHEN :terminal THEN now() END,
    payload_ciphertext = CASE WHEN :terminal THEN NULL ELSE payload_ciphertext END,
    lease_owner = NULL, lease_until = NULL, next_attempt_at = :next_at, updated_at = now()
WHERE id = :id AND lease_owner = :worker AND status = 'sending';

-- Audit append (inside the caller's transaction)
SELECT pg_advisory_xact_lock(724001);
SELECT hash FROM primero_audit_event ORDER BY id DESC LIMIT 1;
INSERT INTO primero_audit_event (...) VALUES (...);
```

## Appendix D: Module reference by backlog issue

| Issue | Module(s) |
|---|---|
| #30, #33, #34 (OPENCHS-facing contract) | `api/`, `services/submission.py`, `services/queries.py`, `callback/` |
| #31, #32 (validation, ABR) | `mapping/engine.py`, `mapping/transforms.py` |
| #36 (design and interface) | This document; `api/openapi.yaml` |
| #37 (login, limited account) | `client/auth.py`, `client/http.py` |
| #38 (minimum data, mapping) | `mapping/`, `config/lesotho.mapping.yaml` |
| #39 (create referral, UUID) | `worker/executors.py: CreateReferralExecutor` |
| #40 (updates) | `worker/executors.py: SendUpdateExecutor` |
| #41 (queue, retries) | `worker/loop.py`, `worker/retry.py`, `worker/breaker.py` |
| #42 (no duplicates) | `services/submission.py`, `worker/reconcile.py`, claim/lease SQL |
| #43 (audit) | `audit/`, `crypto/`, `primero_purge` |
| #44 (admin, alerts) | `admin.py`, `alerts/`, status page |
| #45 (mock) | `mock_primero/` |
| #63 (environments) | Deployment files, `primero_check` |

## Appendix E: Glossary

| Term | Meaning |
|---|---|
| Operation | One Create Referral or Send Update, with its own ID, idempotency key, attempts and audit |
| Referral ref | Gateway identifier for a referral, returned to OPENCHS |
| Case UUID | Primero case ID generated by the gateway before the first attempt; links all later updates |
| Step | Position inside an operation (`create_case`, `refer`, `patch`, `fetch_display_id`, `done`) |
| Lease | Time-limited ownership of an operation by one worker |
| Circuit breaker | Gateway-wide switch that stops sending while Primero is down, so an outage does not use up per-operation retries |
| Outbox | A table of messages to be sent, written in the same transaction as the change that caused them and then delivered with retries |
| Drain | Controlled delivery of the backlog built up during an outage |
| Unresolved | Outcome unknown; reconciliation decides before anything is resent |
| Needs Action | A person must fix data, configuration or permissions |
| Delivered | Primero accepted the technical operation. It is not a Ministry decision |
| Drift | The live Primero configuration no longer matches the approved mapping |
| Level 1/2/3 evidence | Unit / simulated against mock / verified on the Lesotho instance |
