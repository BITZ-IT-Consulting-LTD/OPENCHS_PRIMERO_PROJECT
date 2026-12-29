# OPENCHS Child Helpline Gateway: Lesotho Primero CPIMS+ Integration

## System Design Document

| | |
|---|---|
| System | OPENCHS Child Helpline gateway, Lesotho Primero deployment |
| Code | `apps/gateway/` in this repository: Django project `gateway`, app `primero` |
| New module | `primero`: outbound integration from OPENCHS Child Helpline to Lesotho Primero CPIMS+ |
| Direction | Outbound: OPENCHS Child Helpline → Lesotho Primero CPIMS+ (API v2) |
| Stack | Python 3.12, Django 5.2, Django REST Framework 3.18, PostgreSQL 16, Redis 7, gunicorn, nginx, Docker Compose |
| Document type | System Design Document |
| Version | 1.0 |
| Status | Issued for D3. The delivered gateway implements this design |

---

## Reviewer overview

This page is for a reviewer who has not seen the gateway before. It says what the gateway does, what it does not do, which guarantees it gives and where each is described and tested. The numbered sections below hold the detail.

### What the gateway does

The OPENCHS Child Helpline gateway (the gateway) carries a referral from the OPENCHS helpline platform to the Lesotho Primero CPIMS+. When a helpline agent confirms a referral, OPENCHS sends it to the gateway's API. The gateway checks it, maps it to Primero's fields using an approved mapping, stores it safely and returns at once. A separate worker then creates the case in Primero, refers it to the service's recipient, and sends later updates to the same case. OPENCHS reads the status of every step from the gateway.

It is a store-and-forward service: Primero can be down for hours or days and the agent is never blocked and nothing is lost (§1.1, §3.1).

```mermaid
flowchart LR
    OC["OPENCHS<br/>Child Helpline"] -->|"POST /referrals, /updates, /consent<br/>client key + Idempotency-Key"| API["Gateway API<br/>validate · map · check approvals"]
    API -->|"one transaction:<br/>referral + operation + audit"| DB[("PostgreSQL<br/>queue · state · audit")]
    DB --> WK["Worker<br/>claim · send · reconcile · retry"]
    WK -->|"Primero API v2:<br/>create case · refer · update"| PR["Primero CPIMS+"]
    WK -->|"outcome of each step"| DB
    DB -->|"GET /operations · status feed<br/>optional signed callback"| OC
```

### What the gateway does not do

| It does not | Detail |
|---|---|
| Decide what is sent | The Ministry owns the mapping. Every code-table row and every service recipient needs a recorded approval; until then the value is held, not guessed (§8.3, §8.4.3, [FIELD_MAPPING.md](FIELD_MAPPING.md)) |
| Say the Ministry accepted a referral | `delivered` means the referral reached Primero. `business_status` is `not_confirmed` unless case progress is switched on (§6.3, §8.12) |
| Read case content back from Primero | Only two statuses (referral status, case open or closed), when case progress is switched on. Off by default (§8.12) |
| Delete records in Primero | Withdrawn consent stops unsent work; delivered data stays and the case lifecycle is managed in CPIMS+ (§6.3, [KNOWN_GAPS.md](KNOWN_GAPS.md) section 2) |
| Re-refer a case as an update | Refused: one live referral per helpline case. Onward referral is done by the caseworker in CPIMS+ (§6.3, [KNOWN_GAPS.md](KNOWN_GAPS.md) section 1) |
| Send attachments, recordings or the case plan | These paths are on a deny-list (§8.4.3) |
| Send the supporting-material indicator | No rule writes it; it stays omitted (§8.4.8) |
| Look up Primero's option IDs for each post | Approved, versioned code tables are used and checked against Primero's live configuration (§8.4.7) |
| Act as an HTTP proxy | It holds durable state; it is not Kong or an nginx pass-through (§1.1) |

### Guarantees

| Guarantee | How it is kept | Where |
|---|---|---|
| No duplicate cases | The case UUID is derived from the client and the OPENCHS referral ID before the first attempt. Three idempotency layers. An uncertain outcome (timeout, lost reply) is checked in Primero before anything is resent; referrals are read before they are written | DD-05, DD-06, DD-07, §6.3, §8.5, §8.7 |
| Nothing unapproved is sent | A value without an approved code-table row is held as `unmapped_value`. A service is inactive until it has an approved recipient. Production activation of a mapping needs two people. Protected and never-send fields are refused by name | §8.3, §8.4.3, §8.4.5 |
| No case content in logs | Logs, alerts, audit events, metrics and API errors carry IDs, statuses and error classes only. A redacting filter backs this up | §13.1, §14.1 |
| Encrypted payloads, deleted after delivery | Only the mapped payload is stored, encrypted (Fernet) and bound to its operation. It is removed when the operation is delivered or cancelled | §5.3, §13.2 |
| Retries at 1, 5, 30 and 120 minutes | Four retries per operation at exactly those waits (jitter is opt-in). A permanent error is never retried | §10.4 |
| Outages do not burn retries | A circuit breaker stops sending when Primero is unreachable, probes with back-off and resumes by itself. Accepted referrals are never discarded automatically | DD-13, §10.4 to §10.6 |
| Tamper-evident audit chain | Every event is hash-chained; the database role cannot update or delete audit rows; the chain is verified daily | §8.9, §13.3 |

### Where to find what

| You want | Go to |
|---|---|
| The calls OPENCHS makes, with sample requests and responses | [API_GUIDE.md](API_GUIDE.md); the specification is [openapi.yaml](openapi.yaml); the contract is §6 |
| Which OPENCHS field goes to which Primero field, and what is approved | [FIELD_MAPPING.md](FIELD_MAPPING.md) (generated from the mapping); the rules are §8.3 and §8.4 |
| How to install, configure, rotate secrets and support the gateway | [SETUP_AND_SUPPORT.md](SETUP_AND_SUPPORT.md); the settings are §12 |
| Environments, versions and secret stores | [ENVIRONMENTS.md](ENVIRONMENTS.md) |
| What is not built, and the limits | [KNOWN_GAPS.md](KNOWN_GAPS.md) |
| Test scenarios, with inputs, expected and actual results | [evidence/D3_TEST_REPORT.md](evidence/D3_TEST_REPORT.md); the test levels are §17 |
| Security test results | [SECURITY_TEST_REPORT.md](SECURITY_TEST_REPORT.md); the design is §13 |
| What was verified on the Lesotho test system | §18.1 |
| Deployment, acceptance and rollback of configured integrations | [GATEWAY_INTEGRATIONS_RUNBOOK.md](GATEWAY_INTEGRATIONS_RUNBOOK.md); [GATEWAY_SECURITY_REVIEW.md](GATEWAY_SECURITY_REVIEW.md) |
| Data model, state machine, retries, concurrency | §5, §9, §10, §11 |
| Alerts, the watchdog and the readiness check | §14.4 to §14.6 |

---

## Contents

[Reviewer overview](#reviewer-overview)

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
18. [Verification and decisions](#18-verification-and-decisions)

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
- case progress from Primero, status only: the status of the gateway's own referral and whether the case is open or closed (§8.12). It is off by default and switched on per environment (§18.2);

**Out of scope for this delivery:**
- receiving *content* from Primero: notes, rejection reasons, services, interventions or case plans. Only the two statuses above are read;
- transferring attachments or recordings;
- transferring the case plan;
- routing to non-Ministry providers;
- identity-registry (ABR) verification.

**Decisions on what is not offered** (§18.2):
- re-referral is not offered: the caseworker refers the case on from CPIMS+;
- cancellation is not an update type: an operator cancels unsent work, and a delivered case is closed in CPIMS+;
- perpetrator details, nationality and reporter details are not sent.

The request and callback contract with OPENCHS is the one in §6.

Section 8.12 describes the case progress poller.

### 1.3 Audience

Backend developers building and maintaining the module, the Primero technical lead reviewing the interface, and the people who will operate the gateway.

### 1.4 Design constraints

| Constraint | Consequence |
|---|---|
| Same stack and operating model as the existing OPENCHS Child Helpline gateway (`openchscfc`) | Base settings, Docker image, entrypoint and Compose conventions are taken from it; the Primero code is its own project, so no other client is affected |
| Primero API v2: HTTP Basic (native), session cookie, or an IdP Bearer token (§7.1); no token is issued by Primero | Authenticator chosen by `PRIMERO_AUTH_MODE`, with a pause after a refused login |
| Primero addresses referrals to a **user** | Service → recipient routing table in configuration |
| Child-protection data | Minimum fields only; encrypted at rest while queued; deleted after delivery; never logged |
| Either system can be unreachable for hours or days | Durable queue, per-operation retries plus a circuit breaker that pauses delivery during outages without consuming retries; undelivered work is never discarded automatically; the agent is never blocked (§10.4–10.8) |
| A duplicate case in CPIMS+ is a critical defect | Client-generated case UUID, idempotency keys and reconciliation |
| Field names and code lists change without a software release | Versioned mapping file, validated at startup |

### 1.5 Relationship to the inception report

The design follows the D1 Inception Report v2.9 except where the Primero source (tag `v2.16.0`, commit `d2f07608ef`) shows the report's description of Primero to be inaccurate. These points go back to the project as change notes:

| Inception report | This design | Reason |
|---|---|---|
| Annex B.4 and contract item CT2-70: the gateway authenticates with a JWT from `POST /api/v2/tokens` | HTTP Basic (native), session cookie, or a Bearer token from an external identity provider, chosen by `PRIMERO_AUTH_MODE` (§7.1) | Native Primero v2.16 login returns a session cookie and no token; a Bearer token exists only in identity-provider mode. The Lesotho test system accepts basic authentication over HTTPS (§18.1) |
| Annex B.1: upstream commit `622e0d2d6d` is v2.16.0 | v2.16.0 is tag commit `d2f07608ef`; the exact Lesotho release is recorded at installation | Traceability |
| Annex B.3: OPENCHS generates the case UUID | The gateway derives it from the client and `openchs_referral_id` (§8.3) | Same duplicate protection with no change to OPENCHS (adopted; OPS-003) |
| Annex B.2: PATCH subform arrays are merged and appended | Rows merge only when each carries a client `unique_id`, so the gateway sends one on every row (§8.6) | A row without `unique_id` is appended again on every replay |

---

## 2. System context

```mermaid
flowchart LR
    AG["Helpline agent"] --> OC["OPENCHS<br/>Child Helpline"]
    OC -- "HTTPS · client key<br/>Create Referral / Send Update" --> GW["OPENCHS Child Helpline gateway<br/>module: primero"]
    GW -- "HTTPS · Basic or Bearer<br/>Primero API v2" --> PR["Lesotho Primero CPIMS+"]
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
| DD-09 | Secrets in the environment or in files from a secret store (`NAME` or `NAME_FILE`, §12.5) only; **no web UI that edits `.env`**; read-only configuration status page instead | Admin UI to edit settings | Keeps credentials out of the web tier. Settings changes need a restart anyway. Mapping changes need review, not a form (§12.4) |
| DD-10 | Hash-chained, append-only audit table, with database grants preventing update/delete | Plain log files | Tamper evidence and queryability, with no sensitive content |
| DD-11 | Status to OPENCHS by **polling** `GET /operations/{id}`, plus an **optional signed callback** | Callback only | Polling works with any OPENCHS deployment; the callback is an improvement when OPENCHS can receive it |
| DD-12 | Referral (not transfer) in Primero, so the integration account keeps write access for Send Update | Transfer | Send Update needs write access to the case after acceptance. Updates to referred cases were delivered on the Lesotho test system (T-09, §18) |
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
| Mapping and service list | Memory of each process, parsed once from the **active snapshot** stored in the database (§8.3) | Changes only when a person activates a new snapshot; web and worker read it by hash |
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
    L4["Infrastructure<br/>client/ (Primero HTTP) · crypto/ · audit/ · alerts/ · callbacks/"]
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
├── gateway/                    # Django project: settings, secret_store.py (NAME / NAME_FILE secrets), urls, wsgi
├── docs/                       # this document and the other deliverable documents; openapi.yaml; evidence/
├── docker-compose.yml, docker-compose.prod.yml, Dockerfile, entrypoint.sh, .env.example, requirements/
├── deploy/                     # db_roles.sql, nginx/, backup.sh, restore.sh, maintenance.sh (§16)
├── scripts/                    # restore_drill.sh, key_fingerprint.py, demo.sh, openchs_send_referral.py
└── primero/                    # the app below

primero/
├── apps.py                     # AppConfig
├── models.py                   # ClientCredential, Referral (incl. consent decision), ConsentRecord, Operation,
│                               # Attempt, AuditEvent, StatusEvent, CallbackOutbox, CallbackAttempt, GatewayState,
│                               # WorkerHeartbeat, JobRun, Alert, Outage
├── enums.py                    # OperationType, OperationStatus, Step, ErrorClass, NeedsActionCode, LinkageState
├── identifiers.py              # deterministic case UUID (UUIDv5), referral reference (LSR- + ULID)
├── health.py                   # readiness checks shared by /health and primero_check
├── checks.py                   # Django system checks that refuse an unsafe production start (§13)
├── security.py                 # failed-authentication audit and alerting (client keys, admin logins)
├── alerts.py                   # open and resolve de-duplicated alerts (§14.4)
├── notify.py                   # e-mail and signed webhook notifications for alerts
├── migrations/                 # incl. 0003: append-only trigger on the audit table; the status-event trigger
│                               # on the operation table (§5.2, §6.4)
├── callbacks/                  # optional signed status callback (§6.4)
│   ├── signing.py              # Standard Webhooks signature: sign, verify, new secret
│   ├── client_secrets.py       # per-client signing secret, encrypted with the payload key
│   ├── transport.py            # SSRF-safe sender: https, address checks, pinned connect, no redirects, caps
│   └── sender.py               # outbox sender: claim with lease, capped exponential backoff with full jitter, give up and alert
├── api/
│   ├── authentication.py       # ClientKeyAuthentication (DRF), source-IP check
│   ├── keys.py                 # client key format, hashing, constant-time compare
│   ├── middleware.py           # X-Request-ID, body size limit (413)
│   ├── throttling.py           # per-client rate limits: submissions and status reads (DD-14)
│   ├── parsers.py              # JSON parser: body size on the bytes read, nesting-depth limit
│   ├── serializers.py          # envelope + case serializers, field-level validation
│   ├── views.py                # Health, Services, Referrals, ReferralValidate, Updates, Consent,
│   │                           # ReferralDetail, OperationDetail, OperationList (changed_since feed)
│   ├── errors.py               # error envelope, DRF exception handler, handler404/handler500
│   └── urls.py
├── services/
│   ├── submission.py           # submit_create_referral(), check_create() (dry run), submit_update(),
│   │                           # record_consent() (withdrawal stops unsent work)
│   ├── queries.py              # operation and referral status bodies (business_status, progress),
│   │                           # the changed_since feed and its cursor, the callback body
│   ├── operator_actions.py     # retry, cancel, resolve, clear circuit, revalidate (§8.10)
│   ├── verification.py         # post-incident "verify deliveries since" (§10.7)
│   ├── display_ids.py          # display-ID backfill (§10.6)
│   ├── progress.py             # case progress poller: referral and case status from Primero (§8.12)
│   └── retention.py            # purge of terminal operations and old audit events (§5.3)
│   (also: routes.py, envelope.py, safeguarding.py, workbench*.py, reference_*.py, connection_config.py)
├── mapping/
│   ├── schema.json             # JSON Schema for the mapping file
│   ├── config.py               # MappingConfig, loader, CSV code tables with provenance, hash; serves the
│   │                           # active snapshot
│   ├── activation.py           # validate-then-activate, snapshots, history, rollback, production gate (§8.3)
│   ├── transforms.py           # split_name, epoch_or_iso_to_date, lookup, trim, digits_only, ...
│   ├── engine.py               # build_create(), build_update(), consent rules
│   └── drift.py                # compare the mapping with live Primero forms, lookups, locations, users
├── connectors/                 # destination connectors (§8, Destination connectors)
│   ├── auth.py                 # Authenticator, BasicAuth, BearerAuth: pause, credential re-read (§7.1)
│   ├── errors.py               # error hierarchy (§10.1)
│   ├── rest.py                 # generic REST connector
│   └── primero/
│       ├── connector.py, steps.py, schema.py, progress.py, config.py
│       └── client/             # http.py (TLS policy, timeouts, classify), auth.py (SessionAuth, selection by
│                               # PRIMERO_AUTH_MODE), api.py (PrimeroClient: create_case, refer_case, patch_case,
│                               # get_case, list_referrals, get_forms, get_lookups, get_locations,
│                               # get_referral_recipients, probe)
├── worker/
│   ├── loop.py                 # Worker: run(), claim one operation, process(), drift gate, shutdown
│   ├── queue.py                # claim with SKIP LOCKED, per-operation lease renewal, sweep, poison guard
│   ├── executors.py            # CreateReferralExecutor, SendUpdateExecutor (read-before-refer, consent
│   │                           # re-check, reconciliation)
│   ├── reconcile.py            # PRIMERO_RECONCILE_MODE (automatic / assisted)
│   ├── circuit.py              # gateway-wide circuit breaker backed by GatewayState (single-flight probe)
│   ├── drain.py                # backlog drain rate after an outage (token bucket in GatewayState)
│   ├── recovery.py             # OutageRecovery: steps 1 to 4 of §10.6, run once when the circuit closes
│   ├── backoff.py              # full jitter (circuit and opt-in retry jitter), Retry-After cap, counter caps
│   └── alert_eval.py           # alert rules
├── crypto/
│   ├── payload.py              # PayloadCipher (MultiFernet, key ids)
│   └── binding.py              # binds a held payload to its operation id and case UUID
├── audit/
│   ├── writer.py               # record(): advisory lock + hash chain, allow-listed data keys
│   ├── chain.py                # hash computation shared by writer and verifier
│   ├── verify.py               # chain verification (primero_check --audit), purge checkpoints
│   └── redaction.py            # redacting log formatter (messages and tracebacks)
├── observability/
│   ├── logging.py              # JSON formatter, request-id context, the shared logging configuration (§14.1)
│   └── metrics.py              # Prometheus text rendering and the /metrics view (§14.2)
├── admin_lockout.py            # admin login lockout (§13.1)
├── admin.py                    # restricted, metadata-only admin (viewers / operators) + operator actions
├── admin_status.py             # configuration status page and mapping page (§12.4)
├── templates/admin/primero/    # status, mapping, operator action and operation pages
├── management/commands/
│   ├── primero_worker.py
│   ├── primero_check.py        # deep check (config, DB, login, drift, heartbeat, audit chain)
│   ├── primero_readiness.py    # read-only pre-go-live check, OK/FAIL per check (§14.6)
│   ├── primero_watchdog.py     # gateway-down alert, run from cron on another machine (§14.5)
│   ├── primero_discover.py     # report of a Primero instance's configuration with draft mapping rows
│   ├── primero_mapping.py      # check / worksheet / show / activate / rollback / history
│   ├── primero_ops.py          # bulk retry, revalidate, verify-since
│   ├── primero_purge.py        # retention purge (§5.3)
│   ├── primero_rotate_keys.py  # re-encrypt held payloads with the newest key
│   ├── primero_alerts.py       # alert evaluation outside the worker, on its own
│   ├── primero_scheduler.py    # the scheduler service: alert evaluation, the display-ID backfill (§10.6), the case progress poll (§8.12), daily audit verification
│   ├── primero_backfill_display_ids.py  # manual display-ID backfill
│   ├── primero_progress.py     # manual case progress poll (§8.12)
│   ├── primero_keys.py         # fingerprints of the payload keys and the UUID namespace (§16.6)
│   ├── primero_callbacks.py    # sends the status callbacks of the outbox (callbacks service)
│   ├── primero_callback_config.py  # enable / rotate / disable / show a client's callback
│   ├── primero_client_key.py   # create / rotate / revoke OPENCHS client keys
│   └── primero_operator.py     # create an admin viewer or operator
├── config/
│   ├── lesotho.mapping.yaml    # business configuration (no secrets)
│   ├── lesotho/*.csv           # code tables (OPENCHS code -> Primero ID), only approved rows are sent
│   └── mock.mapping.yaml       # mapping for development and tests against the mock
├── mock_primero/               # fake Primero API v2 (dev/test settings only), modelled on v2.16 behaviour
│   ├── views.py  urls.py  store.py (state + fault scenarios)  config_data.py  validation.py
└── tests/                      # pytest: API, mapping, delivery safety, consent, governance, operators, audit
```

Outside `primero/`: `deploy/db_roles.sql` (database roles, §13.3), `gunicorn.conf.py` (redacting log format), `docker-compose.override.yml` and `.env.dev.example` (development only).

Re-referral is not offered through the gateway (§6.3): the caseworker refers the case on from CPIMS+.

### 4.4 What we reuse from the existing gateway

| Reused from `openchscfc` | How |
|---|---|
| Stack and pinned versions (Django 5.2, DRF 3.18, gunicorn, psycopg2, requests) | `requirements/base.txt` uses the same versions |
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
| `callback_enabled` | boolean | not null default false | The status callback (§6.4) is off until an operator enables it |
| `callback_url` | varchar(500) | not null default '' | Receiver URL; checked against the transport policy when set and again on every send |
| `callback_secret_ciphertext`, `callback_secret_key_id` | bytea, smallint | null | Signing secret encrypted with the payload key (§13.2). Unlike a client key it must be readable to sign. Never returned by an endpoint, the admin or a log |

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
| `consent_status` | varchar(16) | blank | `given`, `declined`, `withdrawn`, `not_obtainable` (four states, not a boolean). Current state; blank only on rows that pre-date the field |
| `lawful_basis` | varchar(16) | blank | `consent`, `vital_interests` |
| `consent_obtained_from` | varchar(16) | blank | `child`, `caregiver`, `other` |
| `consent_authorised_by` | varchar(150) | blank | Staff identifier of the supervisor who authorised a vital-interests referral. Never a name of the child or a case value |
| `consent_updated_at` | timestamptz | null | When the current state was recorded |
| `emergency`, `partial`, `supervisor_consulted` | bool | not null | From the envelope. `partial` is cleared when a `complete_partial` update is accepted |
| `confirmed_at` | timestamptz | null | Agent confirmation time from the envelope |
| `progress_referral_status` | varchar(16) | blank | Status of the gateway's own referral transition in Primero: `in_progress`, `accepted`, `rejected`, `done`, `revoked`. Blank until read (§8.12) |
| `progress_case_status` | varchar(16) | blank | `open` or `closed`, from the Primero case. Blank until read (§8.12) |
| `progress_changed_at`, `progress_checked_at` | timestamptz | null | When either status last changed, and when the poller last read the case |
| `created_at`, `updated_at` | timestamptz | not null | |

These are metadata only, so Ministry-facing and audit views can show who decided what without storing case content.

#### `primero_consent_record`

One row per consent decision recorded through `POST /referrals/{ref}/consent`: history plus the idempotency record of that endpoint. Columns: `id`, `referral_id` (FK), `client_id` (FK), `idempotency_key`, `request_fingerprint`, `status`, `lawful_basis`, `authorised_by`, `recorded_by`, `cancelled_count`, `created_at`; unique (`client_id`, `idempotency_key`). No case content.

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
| `attempt_count` | integer | not null default 0 | Total attempts, for history |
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
- `ix_op_due` on (`next_attempt_at`) WHERE `status IN ('queued','retry_wait','unresolved')` (the claim also takes `unresolved` in automatic reconcile mode);
- `ix_op_lease` on (`lease_until`) WHERE `status = 'sending'`;
- `ix_op_referral_seq` on (`referral_id`, `seq`);
- `ix_op_status` on (`status`), for the dashboard.

#### `primero_attempt`

History of every attempt, used as evidence. No request or response bodies are stored.

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | |
| `operation_id` | uuid FK | |
| `attempt_no` | integer | |
| `step` | varchar(24) | |
| `started_at`, `finished_at` | timestamptz | |
| `outcome` | varchar(16) | `ok`, `transient`, `permanent`, `auth`, `uncertain` |
| `http_status` | smallint null | |
| `error_code` | varchar(64) null | e.g. `ReadTimeout`, Primero error `code` |
| `duration_ms` | integer | |
| `worker_id` | varchar(64) | |

#### `primero_audit_event`

Append-only. The application database role has `INSERT, SELECT` only on this table (`deploy/db_roles.sql`), and a database trigger (migration 0003) rejects `UPDATE` and `DELETE` for every role unless the purge job has set `primero.audit_purge = on` for its transaction (`audit.writer.allow_purge()`) and, where the `gateway_maint` role exists, connects as a member of it. `TRUNCATE` is not covered by the trigger; only the owner role holds it.

| Column | Type | Notes |
|---|---|---|
| `id` | bigserial PK | Chain order |
| `occurred_at` | timestamptz | |
| `event_type` | varchar(40) | §8.9 |
| `actor_type` | varchar(10) | `client`, `system`, `operator` |
| `actor_id` | varchar(150) | Initiating OPENCHS agent identifier for client-originated events (the calling OPENCHS client is recorded alongside in `data.openchs_client`), worker ID, or operator username |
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
| `primero_status_event` | One row per operation status change and one per progress change of its referral: the `changed_since` feed and the source of callbacks (§6.4) | `id` (identity), `txid` (id of the writing transaction), `event_uid` (unique, the id OPENCHS deduplicates on), `operation_id`, `client_id`, `status`, `kind` (`status` or `progress`, default `status`), `occurred_at`. Index (`client_id`, `txid`, `id`). Written only by the triggers below |
| `primero_callback_outbox` | Durable queue of status notifications to OPENCHS (§6.4). Only for clients with the callback enabled | `id`, `operation_id`, `client_id`, `event_id` (one to one with the status event), `status` (`pending`, `delivered`, `expired`), `body` (status data only, no case content; empty until the first attempt, then frozen), `attempts`, `next_attempt_at`, `delivered_at`, `last_http_status`, `last_error` (a code), `created_at` |
| `primero_callback_attempt` | Metadata of each callback attempt | `outbox_id`, `attempt_no`, `attempted_at`, `outcome` (`delivered`, `http_error`, `network_error`, `refused`), `http_status`, `error_code`, `duration_ms`. No request or response body |
| `primero_outage` | One row per Primero outage (circuit opened → closed) | `id`, `opened_at`, `closed_at`, `failures_seen`, `operations_requeued` |
| `primero_alert` | Open alerts and de-duplication | `id`, `kind`, `dedup_key` (unique where `resolved_at` is null), `opened_at`, `last_notified_at`, `resolved_at`, `occurrences` |

**Status event trigger.** `primero_status_event()` (migration 0006) runs after an insert on `primero_operation` and after an update of `status` that changes it. It inserts the `primero_status_event` row and, when the client has `callback_enabled`, the `primero_callback_outbox` row, in the transaction of the change itself. Every writer (API, worker, sweeper, operator actions) is covered without code of its own, and a rolled-back change leaves no event and no callback. Events and outbox rows are deleted with their operation by the retention purge.

**Progress event trigger.** `primero_progress_event()` (migration 0007) runs after an update of `progress_referral_status` or `progress_case_status` on `primero_referral` that changes either. It inserts a `primero_status_event` row with `kind = 'progress'` for the referral's latest `create_referral` operation (its current status, the writing transaction's id, a fresh `event_uid`) and, when the client has `callback_enabled`, the outbox row, exactly as the operation trigger does. A referral without a create operation gets no event. The `gateway_app` role needs no extra privilege: it already holds `INSERT` on both tables (§13.3).

ReferenceSet stores an immutable vocabulary version per source and name, with its import time, origin and content digest. ReferenceItem stores the code, label, parent code and depth. Reimporting identical data reuses the existing version.

The workbench stores draft YAML and its active base hash in `primero_mappingdraft`. A revision check prevents one edit from overwriting another. Checks are recorded against the exact mapping hash. `primero_valuerowreview` holds row confirmations and pending suggestions, and `primero_samplepayload` holds the encrypted sample for each operation type on a draft. Samples are bound to the draft and operation type.

`Destination` stores the connector type, environment and connection settings. `Route` records the source, destination, code, approved operation types and data-sharing reference. `ConfigChange` stores the proposal, its base fingerprint and approval metadata. `ReferenceConnection` stores the source, vocabulary name, HTTPS root, environment variable name, schedule and most recently observed immutable version. The status and progress triggers record the destination on both the event and callback outbox row.

The destination and route ledger links each referral and operation to its delivery destination. Existing rows, their service codes, and outage records are backfilled to `primero-lesotho`. The default source uses the existing Primero mapping. Opted-in sources select an approved route by `referral.route_code` or `referral.service_code`. Both codes must agree when supplied together. Explicit routes scope referral, operation and consent idempotency to the source and route. The legacy uniqueness scope stays at zero. Referrals and operations retain their selected destination and route for subsequent updates.

### 5.3 Data lifecycle and retention

| Data | Created | Removed |
|---|---|---|
| Mapped payload (`payload_ciphertext`) | At intake | Set to NULL in the same transaction that moves the operation to `delivered` or `cancelled`. For any undelivered status (`queued`, `retry_wait`, `unresolved`, `failed`, `needs_action`) it is **kept until delivered or cancelled by an operator** and never purged automatically. Undelivered work older than the `PRIMERO_UNDELIVERED_ALERT_DAYS` thresholds raises escalating alerts |
| Referral, operation, attempt metadata | At intake / attempt | `primero_purge` after `PRIMERO_RETENTION_DAYS` (default 730), **only for terminal operations**; undelivered work is never purged |
| Audit events | Always | Purged after retention by a privileged maintenance role. The purge records a checkpoint event (the hash of the last purged row) so the remaining chain still verifies |
| Raw helpline payload | Never stored | n/a |
| Synthetic workbench sample | Staff upload, encrypted with the payload key | Unavailable after one day and deleted by `primero_purge`. Key rotation includes stored samples |

---

## 6. Interface design: inbound API

Base path: `/api/primero/v1/`. Content type: JSON (UTF-8). Maximum body: 256 KB (enforced in nginx and Django, in Django on the bytes actually read). JSON nested deeper than 32 levels is refused. Bodies sent with `Transfer-Encoding: chunked` are refused: send a `Content-Length`.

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
| 400 | `malformed_request` | Invalid JSON or wrong types, an invalid `changed_since` cursor or `limit`, a missing or malformed `Idempotency-Key` (field `Idempotency-Key`, code `required` or `invalid`) |
| 400 | `invalid_json` | JSON nested deeper than 32 levels |
| 401 | `unauthenticated` | Missing, invalid or revoked key |
| 403 | `forbidden` | IP not allowed or client inactive |
| 404 | `not_found` | Unknown `referral_ref` or `operation_id` for this client, or unknown path under `/api/` |
| 409 | `referral_not_linked` | Send Update before the referral has a confirmed Primero case |
| 409 | `operation_in_progress` | Same idempotency key is still being processed in a concurrent request |
| 409 | `duplicate_referral` | The same `openchs_referral_id` was already submitted under another idempotency key |
| 409 | `case_already_referred` | A live referral already exists for this `case.id` under this client; `fields` carries `{"path": "case.id", "code": "already_referred", "referral_ref": "<existing>"}` (§6.3) |
| 405 | `method_not_allowed` | Wrong HTTP method |
| 406 | `not_acceptable` | `Accept` excludes JSON |
| 411 | `length_required` | Chunked body; send a `Content-Length` |
| 413 | `payload_too_large` | Body over the limit (checked from `Content-Length` and again on the bytes read) |
| 415 | `unsupported_media_type` | Body is not `application/json` |
| 422 | `validation_failed` | Business validation or mapping failed; `fields` lists every problem |
| 422 | `consent_withdrawn` | Send Update for a referral whose stored consent is `withdrawn` or `declined` (§6.3) |
| 422 | `idempotency_key_reused` | Same key, different body |
| 422 | `service_inactive` | Service code unknown or inactive; on a routed source, a route code that is not the referral's route |
| 429 | `throttled` | Rate limit (submissions and status reads have separate budgets), or too many failed authentications from one address; `Retry-After` is set |
| 500 | `server_error` | Unexpected error; nothing about the request is echoed |
| 503 | `not_ready` | No valid mapping is active, or the gateway is in maintenance |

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
| `referral.confirmed_at` | datetime | Required. ISO 8601 with an explicit offset (`Z` or `+02:00`). A timestamp without an offset is refused (422, field code `timezone_required`) and never read as UTC |
| `referral.emergency` | bool | Default false; enables the emergency minimum-data profile |
| `referral.partial` | bool | Default false. A partial referral (WF-005) is validated against the mapping's `profiles.partial` (until the mapping defines it, the `emergency` profile). Required standard-profile targets still missing are recorded as a count and target names (never values) in the audit; they are completed later with a `complete_partial` update |
| `referral.reporter_anonymous` | bool | Required |
| `referral.supervisor_consulted` | bool | Default false |
| `referral.abr_id` | string | Optional. If present: 12 digits, first digit 0/1, seventh digit 1/2 |
| `referral.consent.status` | enum | `given`, `declined`, `withdrawn`, `not_obtainable` |
| `referral.consent.lawful_basis` | enum | `consent`, `vital_interests` |
| `referral.consent.obtained_from` | enum | Optional: `child`, `caregiver`, `other`. Missing or `null` is stored as blank |
| `referral.consent.supervisor_authorised_by` | string | Required when `lawful_basis = vital_interests` |
| `case` | object | The helpline case object, which must contain `id`, `narrative` and `clients[0]` (the child). Optional: `perpetrators[]`, `reporter_*`, `cat_id_*`, location and incident fields |

**Consent combinations (422 `validation_failed`, field codes):** `lawful_basis = vital_interests` is accepted only when `status` is not `given` (`referral.consent.lawful_basis: vital_interests_requires_no_consent`) and needs `supervisor_authorised_by` (`required`); `status = given` needs `lawful_basis = consent` (`consent_requires_basis_consent`); basis `consent` with any other status is `referral.consent.status: consent_not_given`. Primero's `consent_overridden` is sent as `true` only for `vital_interests`. The decision (four-state status, basis, authoriser, `emergency`, `partial`, `supervisor_consulted`, `confirmed_at`, `initiated_by`) is stored on the referral and written to the audit as metadata.

**Audit actor:** client-originated audit events carry the initiating agent (`referral.initiated_by`, `update.initiated_by`, `recorded_by`) as `actor_id`, and the calling OPENCHS client in `data.openchs_client`.

**Resubmission (same case, never a second one).** The case UUID is `UUIDv5(namespace, client.name + ':' + openchs_referral_id)`, so one `openchs_referral_id` is always one Primero case. OPENCHS resubmits as follows:

| Situation | What OPENCHS does | Gateway behaviour |
|---|---|---|
| Timeout, 5xx, lost response | Resend the same body with the same `Idempotency-Key` | Replay (200) or the winner of the race |
| 422 validation error | Fix the data and send again. A new key is optional: nothing was stored, so the same key with the corrected body also works | Nothing was stored or queued |
| Operation cancelled by an operator before the case was created | Send the corrected body with a **new** `Idempotency-Key` and the same `openchs_referral_id` | The cancelled referral row is reused (same `referral_ref`, same case UUID), its decision fields are refreshed, a new operation is queued, audit `referral_submitted` with `reason_code = resubmitted_after_cancel` |
| Operation `failed`, `needs_action` or `unresolved` | Do not resubmit; ask the operator to retry, resolve or cancel it first | 409 `duplicate_referral` (`referral.openchs_referral_id: already_submitted`) |
| Referral already created in Primero | Never resubmit; use Send Update | 409 `duplicate_referral` |

**One live referral per helpline case.** The case UUID is derived from `openchs_referral_id`, so a second referral for the same child under a new `openchs_referral_id` would open a second Primero case. Intake therefore refuses a create whose `case.id` already has a live referral under the same client: 409 `case_already_referred`, with the existing `referral_ref` in `fields`. A referral whose create operations were all cancelled before reaching Primero is not live and does not block. The check runs in the same transaction that stores the referral, under a transaction-scoped advisory lock keyed on the client and case id, so two concurrent submissions for one case produce exactly one referral. Sending more information about the child is a Send Update; onward referral to a further service is done by the caseworker in CPIMS+ (§6.3).

**Source-scoped envelope profiles.** Create accepts `referral.source_record_id` as an alias for
`referral.openchs_referral_id`. In Create and Send Update, `case.source_case_id` is an alias for
`case.id`. If supplied together, the corresponding identifiers must match after Unicode
normalisation. The aliases share the same idempotency, duplicate detection and deterministic remote
ID. Existing responses keep `openchs_referral_id`. A generic route can omit the case identifier;
when it supplies one, case-level duplicate detection also applies within the route.

The approved route `envelope_profile` defaults to `openchs`, with `reporter_anonymous` required and the
existing optional `abr_id` format. The `generic` profile can require selected envelope fields, name a
source identifier field and validate it with a bounded regex. Routes require the same consent and
lawful-basis checks before delivery to either connector. A non-Primero route can explicitly approve
consent as not applicable when its data-sharing agreement permits it. Declined or withdrawn consent
and vital-interests overrides still follow the safeguarding rules when a consent decision is
provided. Routes can disable the vital-interests override.

**Identifier normalisation.** `openchs_referral_id` and `case.id` are stored in Unicode NFC, so one id typed or composed two ways is one referral. An id already stored in another form keeps that form and its `primero_case_uuid`: the UUID derivation never changes for stored referrals, so reconciliation still finds their cases.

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
 "business_status": "not_confirmed", "progress": null,
 "status_url": "/api/primero/v1/operations/0d5c…"}
```

**`business_status`** is on every referral and operation status body. `delivered` says a referral reached Primero, never that the Ministry accepted it, so OPENCHS must not show `Delivered` as `Accepted` (v2.9 5.3, B.11). While case progress is off (`PRIMERO_PROGRESS_ENABLED`, the default) and whenever no referral status has been read, it is `"not_confirmed"`. Otherwise it follows the status of the gateway's own referral in Primero (§8.12):

| Referral status in Primero | `business_status` |
|---|---|
| none read | `not_confirmed` |
| `in_progress` | `awaiting_acceptance` |
| `accepted` | `accepted` |
| `rejected` | `rejected` |
| `done` | `completed` |
| `revoked` | `revoked` |

**`progress`** is on every operation, referral, intake and event body: `null` while case progress is off, otherwise `{"referral_status": "accepted", "case_status": "open", "changed_at": "…", "checked_at": "…"}`, with a `null` for each value that has not been read. Statuses only: never notes, rejection reasons or any other case content.

A replay with the same key and body returns the **same** body with HTTP 200.

#### `POST /referrals/{referral_ref}/updates` (Send Update)

| Field | Type | Rules |
|---|---|---|
| `update.type` | enum | `supplementary_information`, `complete_partial`, `correction` or `re_referral`. A type is accepted only if the mapping enables it (all but `re_referral` on the Lesotho mapping). `re_referral` is never accepted: the caseworker refers the case on from CPIMS+ |
| `update.reason` | string | Up to 500 characters. Required for the types the mapping marks `requires_reason` (`correction`) |
| `update.initiated_by` | string | Required |
| `update.service_code` | string | Optional and not used: no service is sent on an update, because an update goes to the case the referral already created. A routed source that names a route other than the referral's gets 422 `service_inactive` (`update.route_code: mismatch`) |
| `consent` | object | Optional; same shape as `referral.consent` (`obtained_from` is optional). See below |
| `case` | object | Only the fields being added or changed |

**As implemented (#40):** the `case` object may only contain top-level keys that an approved case rule maps (not the reference field, and not rules that depend on the referral envelope or a `when` condition, such as the reporter phone). A key on `protected_targets` or `never_send` is refused with `protected_field`, any other key with `not_updatable`; an update that maps to nothing gets `{"path": "case", "code": "required"}`. A disabled type gets `update.type: disabled`. `correction` adds a "Correction" note row built from `update.reason`. `re_referral` is refused with `update.type: disabled` where the mapping disables it (the Lesotho mapping) and with `update.type: not_supported` where the mapping enables it (the mock mapping): either way it is 422 `validation_failed` and nothing is queued. `complete_partial` reads the case first and writes only the targets that are still empty, so a value a Ministry user entered in the meantime is kept (audited as `kept_existing_values`). The idempotency fingerprint includes the `referral_ref`. The 409 is checked after the idempotency replay.

**Consent on updates (§8.6):** if the body carries `consent` with `status` `withdrawn` or `declined`, the update is refused with 422 `validation_failed` and the field issue `{"path": "consent.status", "code": "consent_withdrawn"}`, unless `lawful_basis` is `vital_interests` and `supervisor_authorised_by` names a supervisor. Nothing is queued.

**Stored consent wins (§7.3).** Before anything else, the gateway reads the referral's stored consent state. If it is `withdrawn` or `declined` (and not a vital-interests basis with a named supervisor), every Send Update is refused with 422, error code `consent_withdrawn`, field `{"path": "consent.status", "code": "consent_withdrawn"}`, whatever the `consent` object in the request says.

**Identity fields.** `name_first`, `name_middle`, `name_last`, `sex`, `age`, `date_of_birth`, `estimated` and every target of a required profile are identity fields a Ministry user may have edited. A `supplementary_information` or `correction` update that carries a value for one is refused with `{"path": "<source path>", "code": "complete_partial_only"}`. A `complete_partial` update may carry them; the payload bundle lists them under `complete_partial_only`, and the executor must set them only while empty in Primero (fill, never overwrite). A `complete_partial` accepted for a partial referral clears `partial`.

The referral's linkage must be `referred`, otherwise the request gets a 409 `referral_not_linked`. Re-referral (a new `primero_referral` row with `parent_referral_id` that reuses the same `primero_case_uuid`) is not offered as an update; the schema allows for it. See [KNOWN_GAPS.md](KNOWN_GAPS.md) section 1. The response of an accepted update is the same shape as Create.

#### `POST /referrals/{referral_ref}/consent` (Record consent decision)

Records a change of consent after the referral, as v2.9 7.3 requires: it is recorded with an audit trail, it stops further updates, and it does **not** recall referrals already sent. Requires an `Idempotency-Key`.

```json
{"status": "withdrawn", "lawful_basis": "consent",
 "supervisor_authorised_by": null, "recorded_by": "agent.test01"}
```

| Field | Rules |
|---|---|
| `status` | `given`, `declined`, `withdrawn` |
| `lawful_basis` | `consent`, `vital_interests` |
| `supervisor_authorised_by` | Required when `lawful_basis = vital_interests` (staff identifier) |
| `recorded_by` | Required; the agent who recorded the decision (audit actor) |

Same combination rules as on create (`status = given` needs `consent`; `vital_interests` only with a named supervisor and not with `given`), reported as 422 `validation_failed` with field codes under `consent.*`. Response 200:

```json
{"referral_ref": "LSR-01JD…", "business_status": "not_confirmed", "cancelled_operations": 1,
 "consent": {"status": "withdrawn", "lawful_basis": "consent", "supervisor_authorised_by": null,
             "recorded_by": "agent.test01", "recorded_at": "…"}}
```

Effects, in one transaction:
1. The state is stored on the referral and a `primero_consent_record` row is added; audit `consent_recorded` (`consent_status`, `previous_consent_status`, `lawful_basis`, `authorised_by`, `recorded_by`, `cancelled_count`).
2. If the new state stops updates (`withdrawn` or `declined`, without a vital-interests basis and named supervisor), every Send Update of the referral in `queued`, `retry_wait`, `needs_action` or `failed` is cancelled, its encrypted payload removed, and audited as `cancelled` with `reason_code = consent_withdrawn`. Those operations never reached Primero. `sending`, `unresolved` and `delivered` operations are not touched: delivered data is never recalled, and an uncertain one must be settled by an operator.
3. From then on every Send Update gets 422 `consent_withdrawn`. Recording `given` again (basis `consent`), or a vital-interests basis with a named supervisor, re-opens updates.

A replay with the same key and body returns the same answer (200); the same key with a different body is 422 `idempotency_key_reused`. Unknown referral: 404. A create operation still queued is not cancelled by this endpoint (use the operator cancel, §8.10).

#### `GET /operations/{operation_id}`

```json
{"operation_id": "0d5c…", "referral_ref": "LSR-01JD…", "type": "create_referral",
 "status": "delivered", "display_status": "Delivered", "business_status": "accepted",
 "progress": {"referral_status": "accepted", "case_status": "open",
              "changed_at": "…", "checked_at": "…"},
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

#### `GET /operations?changed_since=<cursor>&limit=<n>`

The status feed. It lists the status changes of **this client's** operations, oldest first, so OPENCHS can catch up after its own downtime or a missed callback without polling each operation. It is modelled on a cursor-paginated events list (as in Stripe's `/events`): the client stores the last `next_cursor` and asks for what came after it.

```json
{"data": [
   {"event_id": "6f1c…", "change": "status", "occurred_at": "…", "operation_id": "0d5c…", "referral_ref": "LSR-01JD…",
    "openchs_referral_id": "R-000123", "type": "create_referral", "update_type": null,
    "status": "delivered", "display_status": "Delivered", "business_status": "not_confirmed", "progress": null,
    "primero_case_display_id": "a1b2c3d", "attempts": 1, "needs_action": null, "updated_at": "…"}
 ],
 "next_cursor": "WzEsNDg3NzE4LDEyXQ", "has_more": false}
```

- **Item:** the status body of `GET /operations/{id}` plus `event_id`, `change`, `occurred_at` and `openchs_referral_id`. `change` is `status` when the operation's status changed and `progress` when the progress of its referral changed (§8.12). For a `status` item, `status` and `display_status` are the status at that change and the other fields are the operation's current values, so the latest event of an operation equals `GET /operations/{id}`. A `progress` item is the operation as it is when the item is rendered, with the referral's progress. An operation appears once per status change (`queued`, `sending`, `retry_wait`, `delivered` ...) and its referral's create operation once per progress change. Metadata only: no case content, no payload, no mapped values.
- **Cursor:** opaque (do not parse it). Without `changed_since` the feed starts at the oldest retained event. `next_cursor` is the position of the last item returned; on an empty page it echoes the cursor sent, so it can always be stored and reused. `has_more` is true when another page follows immediately. A cursor that does not decode is 400 `malformed_request` (field `changed_since`, code `invalid_cursor`).
- **`limit`:** 1 to 500, default 100; anything else is 400.
- **Ownership:** every query is filtered by the authenticated client, and a cursor only encodes a position, so one client can never see another client's events or operations. `GET /operations/{id}` and `GET /referrals/{ref}` answer 404 for another client's records.
- **Rate limit:** the feed, `GET /operations/{id}` and `GET /referrals/{ref}` share the status budget (`PRIMERO_STATUS_THROTTLE`, default 300 per minute per client). It is separate from the submission budget (`PRIMERO_API_THROTTLE`), so polling can never block `POST /referrals`.
- **Why an event table ordered by transaction id.** The obvious design (an `updated_at` timestamp, or a sequence value, as the cursor) loses rows: a transaction that starts earlier can commit after a later one, and its row then appears behind a cursor that has already moved on. The feed therefore reads `primero_status_event`, which the trigger (§5.2) fills in the transaction of the change. Events are ordered by (`txid`, `id`), where `txid` is the id of the transaction that wrote them, and an event is shown only when `txid` is below the lowest transaction id still running (`pg_snapshot_xmin(pg_current_snapshot())`). Every transaction that could still add an event with a lower position has then finished, so a position, once returned, never gains an earlier neighbour: no gaps, no duplicates, no reordering under concurrent commits.
- **Latency.** While any transaction is open on the PostgreSQL server, events written after it began are held back until it ends. That is milliseconds for the gateway's own short transactions; a long transaction (for example an idle session in a console, in any database of the same server) delays the feed but never loses an event. Run the gateway on its own PostgreSQL server or database host and set `idle_in_transaction_session_timeout`.

#### `GET /referrals/{referral_ref}`

Returns the linkage state, the Primero display ID, and the latest operation of each type.

#### `GET /health`

| Mode | Check |
|---|---|
| `?probe=live` | Process up |
| default (ready) | DB reachable, a valid mapping active, payload keys and UUID namespace parse, a worker heartbeat in the last 2 minutes |

Returns 200 `{"status": "ok"}` or 503 `{"status": "not_ready"}`. The per-check detail (`checks`: `database`, `worker`, `circuit`, `primero_configured`, `mapping`, `drift`, `secrets`) is added only for an authenticated client or a caller on `PRIMERO_HEALTH_DETAIL_NETWORKS`; it holds states, never data. `?probe=live` checks the database only. It is allow-listed in nginx for the monitoring host.

### 6.4 Optional status callback to OPENCHS

The callback is optional, per client, and off by default. It only makes updates arrive sooner: the polling endpoints and the feed (§6.3) remain the source of truth. It follows the Standard Webhooks specification (standardwebhooks.com): at-least-once delivery, an id per message, a signed timestamp, retries with exponential backoff and jitter, and deduplication by the receiver.

**Configuration** (per client, by an operator): `primero_callback_config enable <client> <url>` sets the URL, switches the callback on and prints a new signing secret once (`whsec_` followed by 32 random bytes in base64); `rotate`, `disable` and `show` (never prints the secret) manage it; `reencrypt` re-encrypts the stored secrets after `primero_rotate_keys`. Every change is an audit event by the operator (`--by`, default the operating-system user) with the client name and the host of the URL, never the secret or the full URL (§8.9). The secret is stored encrypted with the payload key (§13.2), never returned by any endpoint. Only status and progress changes that happen after the callback is enabled are queued; earlier ones are available through the feed.

**Message.**

```http
POST {callback_url}
Content-Type: application/json
webhook-id: 6f1c…                  (the event id, identical on every retry)
webhook-timestamp: 1731400000      (unix seconds, fresh on every attempt)
webhook-signature: v1,<base64 HMAC-SHA256(key, id + "." + timestamp + "." + body)>

{"type": "operation.status_changed", "timestamp": "…",
 "data": {"event_id": "6f1c…", "change": "status", "occurred_at": "…", "operation_id": "…", "referral_ref": "LSR-…",
          "openchs_referral_id": "R-000123", "type": "create_referral", "update_type": null,
          "status": "delivered", "display_status": "Delivered", "business_status": "not_confirmed",
          "progress": null, "primero_case_display_id": "…", "attempts": 1, "needs_action": null, "updated_at": "…"}}
```

- **Body:** the same item as the feed, wrapped in an envelope. Metadata only, never case content. It is rendered on the first attempt and stored, so every retry sends identical bytes. `webhook-id` equals `data.event_id` and the event id in the feed, so a receiver deduplicates once across both channels.
- **Receiver verification:** HMAC-SHA256 with the key decoded from the part of the secret after `whsec_`, over `<webhook-id>.<webhook-timestamp>.<raw body>`, compared in constant time; reject a timestamp more than 5 minutes from its clock; accept the message when any one of the space-separated signatures in `webhook-signature` matches. Answer any 2xx once the message is stored, and deduplicate by `webhook-id`. Any other status, a timeout or a connection error is a failure and is retried. Messages are not ordered: keep the latest by `updated_at` (or `occurred_at`).
- **Outbox:** the trigger of §5.2 writes the `primero_callback_outbox` row in the same transaction as the status change, so a change that rolls back sends nothing and a committed change is never lost. The sender is its own process, `primero_callbacks --loop` (the Compose `callbacks` service), separate from the Primero delivery worker, so a slow or unreachable receiver never delays delivery to Primero. A row is claimed with a short lease before sending, so several senders never send the same row at once and a crashed sender's row is retried.
- **Retries:** after a failure the next attempt is at a random delay between 1 s and `min(PRIMERO_CALLBACK_BACKOFF_CAP_SECONDS, PRIMERO_CALLBACK_BACKOFF_BASE_SECONDS * 2^(attempt-1))` (capped exponential backoff with full jitter; defaults 30 s base, 1 h cap). A failure also moves the client's other waiting rows to the same time without using their attempts, so a down receiver is probed by one message at a time.
- **Giving up:** after `PRIMERO_CALLBACK_MAX_ATTEMPTS` (30) attempts or `PRIMERO_CALLBACK_WINDOW_HOURS` (72) the row becomes `expired`, and an alert `callback_failed` opens for the client (§14.4); it resolves when a later callback to that client is delivered. Disabling the callback expires the waiting rows without an alert. The feed still has every status.
- **Attempt record:** every attempt is stored in `primero_callback_attempt` (outcome, HTTP status, error code, duration; no bodies).
- **SSRF protection** (`callbacks/transport.py`): the URL must be `https` (plain `http` only when `PRIMERO_CALLBACK_ALLOW_HTTP` is on, the default outside production) and carry no credentials. The host is resolved and every address must be global: loopback, private, link-local (including the cloud metadata address), carrier-grade NAT, reserved, multicast and unspecified addresses are refused, also when written as IPv4-mapped IPv6, 6to4 or NAT64, unless a network in `PRIMERO_CALLBACK_ALLOWED_NETWORKS` contains them. The check runs where the connection is made and the socket connects to the checked address itself, so a DNS answer that changes between check and connect (rebinding) cannot reach another host; TLS verification stays on for the original host name. Redirects are not followed (a 3xx is a failure), proxy environment variables are ignored, connect and read timeouts are short, there is an overall deadline, and at most `PRIMERO_CALLBACK_MAX_RESPONSE_BYTES` of the response are read and then discarded. The URL is checked again when it is configured, and a refusal at send time is recorded as an attempt with outcome `refused`.

---

## 7. Interface design: Primero client

This section describes Primero v2.16 as read from its source (tags `v2.16.0` and `v2.16.0.2` and `main` agree on every file cited). Upstream's `doc/api/*.md` is stale in places (it documents a bearer JWT from `POST /tokens` and an error key `code`; the code does neither), so the code is the reference. Items marked ✱ still need confirmation on the Lesotho instance (§18).

### 7.1 Authentication

Native Primero issues **no token**: `POST /api/v2/tokens` answers `{id, user_name, group_permission}` and sets a session cookie (`_app_session`, sliding 60-minute idle timeout). A `token` key exists only in identity-provider mode, where Primero merely validates a Bearer token issued by the external provider. `PRIMERO_AUTH_MODE` chooses:

| Mode | How | When |
|---|---|---|
| `basic` (default) | `Authorization: Basic` on every request. Stateless, skips CSRF, no token lifecycle | Native Primero. Preferred. Confirm the reverse proxy forwards the header ✱ |
| `session` | Cookie from `POST /tokens` plus the CSRF double submit (below); re-login once on a 401 | Native Primero where Basic is blocked. Works with CSRF protection on (the default) or off ✱ |
| `idp` | `Authorization: Bearer <token>`: a static `PRIMERO_BEARER_TOKEN`, or a client-credentials token fetched from `PRIMERO_IDP_TOKEN_URL` and renewed before expiry (re-fetched once on a 401) | Lesotho runs an external identity provider ✱ |

**CSRF in `session` mode** (`app/controllers/application_api_controller.rb:12-13`, `app/controllers/concerns/csrf_protection.rb:60-77`, `config/initializers/devise.rb:18,100`, `config/initializers/primero_configure.rb:27`, `app/services/error_service.rb:18-20`, `app/javascript/middleware/utils/get-csrf-token.js`). Every API controller, Devise's `TokensController` included (`config.parent_controller = 'ApplicationApiController'`), runs `set_csrf_cookie` and `protect_from_forgery with: :exception` unless protection is off (`PRIMERO_USE_CSRF_PROTECTION=false`), the request is Basic (`winning_strategy` is `:http_auth`) or Primero is in identity-provider mode. The token travels as a **double submit**: each response that passed authentication sets the cookie `CSRF-TOKEN` (the masked session token, `SameSite=Strict`), and every POST, PATCH, PUT and DELETE must echo its value in the header `X-CSRF-Token`, which the frontend does. A missing or wrong token answers **403** (`message: "Can't verify CSRF token authenticity."`, no `detail`). There is no meta tag or response header to read in the API, and GETs need no token. Two consequences, both implemented in `SessionAuth`:
- the login itself is protected, and 401 (no valid session) is answered before the CSRF check, so the cookie comes from the public `GET /api/v2/primero` (`skip_before_action :authenticate_user!`, `primero_controller.rb:5`), which also starts the session;
- Devise discards the session's token at login (`clean_up_csrf_token_on_authentication`, `devise.rb:96-100`), so the cookie held from before the login is stale: a second `GET /primero` after the login fetches a valid one. Every later response refreshes the cookie in the jar, and the header is built from the jar on each request. With protection off no cookie is set and no header is sent.

Configured Primero destinations use `basic`, `session`, `bearer` or `idp`. IdP takes `token_url`, `client_id_env`, `client_secret_env` and optional `scope`. The approved token host is bound to both variable names. Configured and environment-based IdP use the same `BearerAuth` and its at-most-once re-authentication on 401. The worker retains the authenticated connector while its approved settings match. Optional client TLS uses a certificate and key on resource requests. The issuer uses the system trust store
unless the proposal sets its own absolute `token_ca_bundle`. The issuer receives the client certificate only
when `token_client_certificate` is enabled and both environment names are bound to that issuer as well as the
resource host. Both token fetch paths refuse redirects and bound the size of the token response. Server verification
and TLS 1.2 or newer apply.

Rules that hold in every mode:
- **`DELETE /tokens` is never called** (not even on shutdown): upstream's `expire_other_user_sessions` then expires every other session of that user, logging out all other gateway processes. `client.logout()` is a no-op.
- **Account lockout:** Devise `:lockable` locks the account for 30 minutes after 6 failed logins, and with Basic every request is a login. A refused credential therefore **pauses**: the process stops sending credentials for `PRIMERO_AUTH_PAUSE_SECONDS` (default 1800), and the circuit opens with reason `auth` and probes no sooner than the same pause (audit `auth_paused`). A wrong password is never retried in a loop. Re-login on a 401 happens once, and only where a 401 can mean "session or token expired" (`session`, `idp` with client credentials); a changed secret file is tried once instead.
- The circuit probe is unauthenticated (§7.3), so a probe can never count as a failed login.
- **Rotation and revocation without a restart.** Each Primero credential (`PRIMERO_USERNAME`, `PRIMERO_PASSWORD`, `PRIMERO_BEARER_TOKEN`, `PRIMERO_IDP_CLIENT_ID`, `PRIMERO_IDP_CLIENT_SECRET`) is read from `NAME` or `NAME_FILE` (§12.5). It is re-read every `PRIMERO_CREDENTIAL_REFRESH_SECONDS` (default 300) and again on a 401. On a 401 the gateway re-reads the secret: if it changed, it retries once (a new login in `session` mode, a new token in `idp` mode); if not, it re-logs in once where that is meaningful (next rule) and otherwise pauses. It never loops. A changed credential lifts a pause, because the pause protected the old, refused one. A cached IdP token is discarded when the client secret changes. A revoked credential (the file emptied, removed or unreadable) stops sending at once: requests fail with `secret_unavailable` and the old value is never used.
- Credentials and tokens live in process memory only and are never logged.

### 7.2 Calls

| Purpose | Call | Success | Handling notes |
|---|---|---|---|
| Create case | `POST /api/v2/cases` `{"data": {"id": "<lowercase uuid>", "module_id": "primeromodule-cp", …}}` | **204** (client id supplied; 200 with the id otherwise; **never 201**) | 409 `A record with this id already exists` means the UUID exists → verify our reference. `module_id` is **mandatory**: without it no form field is writable and the case saves empty and silently; the client refuses to send without it. `id` must be lowercase hex or Primero answers 422 |
| Refer | `POST /api/v2/cases/{uuid}/referrals` `{"data": {...}}` | **200** with the transition (`id`, `type`, `transitioned_to`, `service`, `notes`, `status`, …, `record`) | Permitted params only: `transitioned_to`, `transitioned_to_remote`, `transitioned_to_agency`, `service`, `service_record_id`, `remote`, `type_of_export`, `notes`, `consent_overridden`, `authorized_role_unique_id`, `allow_case_creation`, `service_external_referral_registry`, `service_implementing_agency_registry_id`. `type_of_referral` and `agency` do not exist and are dropped silently. **No uniqueness check**: see §8.5 |
| Update | `PATCH /api/v2/cases/{uuid}` `{"data": {...}}` | 200 with only the changed fields plus `id`, `enabled`, `last_updated_at` (`records/_record.json.jbuilder:3-9`, `record_data_service.rb:25`, `record.rb#select_updated_fields`) | Subform rows merge by `unique_id` (match: deep merge; new id: append; **no id: appended on every replay**; `_destroy: true`: delete). Every row must carry a client lowercase-hex UUID `unique_id`; the client refuses rows without one |
| Read case | `GET /api/v2/cases/{uuid}?fields=a,b` | 200 / 404 for no such case, then 403 for an existing case the role cannot read (`find_record` raises `RecordNotFound` before `authorize!(:read)`: `concerns/record.rb:25-31,132`) | Requested fields are intersected with the role's readable fields: an unreadable field is **omitted**, not an error |
| List referrals | `GET /api/v2/cases/{uuid}/referrals` | 200, the case's referral transitions | Each exposes `id`, `transitioned_to`, `service`, `notes`, `status`, `transitioned_by`. The owner (our integration user) sees all of them |
| Forms | `GET /api/v2/forms?record_type=case&module_id=…` | 200 | **Not paginated** (`per` is ignored upstream): the whole list with every field comes back. Drift check only, never a probe |
| Lookups / locations | `GET /api/v2/lookups`, `/locations` with `per`, `page`, **`order_by=id&order=asc`** | 200 `data` + `metadata` (`total`, `per`, `page`) | Lookups: `per` defaults to 20, capped at 1000 (`concerns/pagination.rb`). Locations override `per`: default 100, **no cap** (`locations_controller.rb:51-53`). Upstream adds **no ORDER BY unless `order_by` is given** (`order_by_property_service.rb:19-22`; `Lookup.list`, `Location.list`), so the rows of two pages can overlap or skip: the client always sends `order_by=id` (the primary key). Locations include disabled ones: drift ignores them |
| Refer-to | `GET /api/v2/users/refer-to?record_type=case&record_module_id=primeromodule-cp` | 200 `[{id, user_name, code, position, location, agency, disabled, services}]` | The module param is **`record_module_id`**; without it only roles with `receive_referral_different_module` are listed and a correct setup looks like `recipient_missing`. `agency` is a string; there is no `full_name` or `agency_id`. The list depends on the caller's role and groups |
| Probe | `GET /api/v2/primero` | 200 | Tiny and public upstream: no credentials sent |

Writes drop what they cannot accept **silently** (unknown keys, fields on forms the role cannot write, all form fields when `module_id` is missing: strong parameters in `concerns/record.rb:119-130`, `json_validator_service.rb#strong_params`) and answer 422 for what they can parse but refuse (an option outside the field's list, a non-integer or out-of-32-bit number, a non-UUID `unique_id`: `record_json_validator_service.rb:15-94`). An option value outside a lookup is therefore **rejected**, never stored. The consequence is silent data loss (for example consent fields the role cannot write, then a referral that fails consent).

**Read-back** (`PrimeroClient.verify_fields_saved`): after a create (not after a 409) and after every PATCH the client reads the fields it just sent with `GET /cases/{uuid}?fields=<sent names>` (`field_selection_service.rb:5-18`: the requested names intersected with the role's readable fields) and compares every sent field that is not empty: lookup values and text must be equal, a date matches the same day or instant (any time zone notation, milliseconds), tick boxes match `true`/`"true"`, numbers match numerically, multi-select lists match in any order, a subform row is found by its `unique_id` and its fields compared one by one. A mismatch raises `FieldsNotSaved` (permanent error, `field` = the field IDs, `subform.field` for a row field, never a value), which the worker records as needs_action (code `fields_not_saved`, detail = the field IDs, which also go in the audit event; §8.5, §10.3). A read that fails is not a verdict and is handled as its own error. Empty sent values are skipped (clearing a field may leave it absent). The check costs one `GET` per create and per update; `PrimeroClient(verify_saved=False)` turns it off.

**`incident_details`** is not a stored field (`child.rb:256-283,408-418`): `GET` builds it from the case's Incident records, a **create** keeps what was sent as inert embedded data and creates no Incident (`new_with_user` does not call `Child#update_properties`), and a **PATCH** pops it and creates or updates real Incident records (`build_or_update_incidents`, matched by `unique_id` as the Incident's `id`, so a row without a UUID creates another Incident on every replay). The client therefore refuses `incident_details` on a create and, like every subform, on a PATCH row without a UUID `unique_id`.

### 7.3 Errors

Body: `{"errors": [{"status": 422, "resource": "/api/v2/cases", "detail": [...], "message": "..."}]}`. There is **no `code` key**. `detail` is optional: for a 422 schema error it is a list of JSON pointers (`["/sex"]`), for a record validation error a field name (`"consent"`, `"transitioned_to"`). `message` may echo values and is never kept. The client keeps the HTTP status, Primero's `status` and the field(s) (pointers joined by commas). A failed login (401) comes from Devise's failure app, not from this JSON. Other statuses: 403 (permission, and CSRF failure), 404, 409, 422, 429 (`{errors: [{status, resource, message: "errors.api.too_many_requests"}]}` with `Retry-After`; `rack_attack.rb`: off by default for the API, 6 logins per user name per minute always), 503 with `Retry-After` while an administrator holds the configuration lock. Request size: Primero's own nginx allows 50 MB (`NGINX_CLIENT_MAX_BODY_SIZE`, `docker/defaults.env:19`); Rails adds no limit, and the gateway's bodies are far smaller.

### 7.4 HTTP policy

- `requests.Session` with an HTTPS adapter; minimum TLS 1.2 via an SSL context; certificate verification always on, optional custom CA bundle;
- connect timeout 5 s, read timeout 30 s (configurable);
- no automatic retries at the HTTP layer: retries are owned by the worker;
- `Retry-After` is read on any response and used for 429 and 503 (§10.4);
- the user agent identifies the gateway version.

---

## 8. Component design

### Destination connectors

The worker uses the connector registry in `primero/connectors/`. A connector owns its ordered steps, transport, discovery and read-back. The worker still owns the queue, consent checks, leases, encrypted bundles, audit and disposition of errors. Primero's existing API v2 client and step logic move under `primero/connectors/primero/`. The configured Lesotho path keeps its existing environment settings, outbound request sequence and request bytes.

REST sends a mapped `body` with a deterministic record ID on create and a stable operation idempotency header. An uncertain write runs the configured record lookup before any resend. A found update is delivered only when read-back confirms its fields. A missing lookup or an ambiguous update is held for an operator. Legacy repair commands stay scoped to Lesotho. REST read-back is opt-in per destination (§8.12).

A REST destination proposal can carry a standalone JSON Schema, an OpenAPI 3 document, or a synthetic request body as a file. The gateway extracts top-level field types, required and read-only flags, and scalar enums. For OpenAPI it selects the configured create or update operation and its `application/json` request schema, following only local references. Standalone schemas and sample inference describe create. The gateway keeps the extracted metadata in the approved destination configuration and discards uploaded documents and example values. Discovery uses this metadata without contacting the destination.

The worker filters claims, circuits, outages and recovery drains by destination. Configured destinations require an approved route for the source and operation type. Django admin connection proposals validate the HTTPS host, DNS address policy, timeouts and credential names. Production approval requires a second person. Each configured credential name must be bound to the host that receives it. REST OAuth account credentials are bound to the token endpoint host. HTTPS transports use TLS 1.2 or newer, verify certificates, refuse redirects and connect to a checked DNS address. Invalid approved configuration or missing credentials disable the affected connection or source route. The
runtime raises a scoped alert. The startup check `primero.E013` warns about destination and reference credentials.
Gateway-wide unsafe settings remain startup errors.

### 8.1 API layer (`api/`)

- `ClientKeyAuthentication(BaseAuthentication)`:
  - parses the header and looks up `key_prefix`;
  - `hmac.compare_digest(sha256(secret), key_hash)`;
  - checks `is_active`, `revoked_at` and IP;
  - updates `last_used_at` at most once a minute.
- Serializers validate structure and types only. Business validation is done by the mapping engine, so the rules live in one place.
- Views are thin and delegate to `services.submission` and `services.queries`. `POST /referrals/validate` calls `submission.check_create`, which runs the same mapping as a real create and persists nothing. `POST /referrals/{ref}/consent` calls `submission.record_consent` (§6.3).
- The exception handler also wraps DRF's own errors (415, 406, 405, 429) and `middleware.py` answers an oversized `Content-Length` with 413 and a chunked body with 411, so every response of the API follows §6.2. `parsers.py` reads the body with the same size limit on the bytes actually received, refuses nesting deeper than 32 levels (400 `invalid_json`) and turns a decoder `RecursionError` into the same answer, so a hostile body is never a 500 that a client would retry.
- A custom DRF exception handler produces the §6.2 envelope. Unexpected exceptions return 500 with the request ID only.
- DRF throttling (`api/throttling.py`): 60 requests per minute per client (`PRIMERO_API_THROTTLE`) for submissions, as protection against runaway loops, and a separate status budget (`PRIMERO_STATUS_THROTTLE`, 300 per minute) for the feed and the two lookups (§6.3). Counters are shared through Redis (DD-14); a refused request gets 429 `throttled` with `Retry-After`. If Redis is unreachable, the request is allowed and a warning is logged.

### 8.2 Submission service (`services/submission.py`)

```python
def submit_create_referral(client, idem_key, body) -> SubmissionResult
def submit_update(client, referral_ref, idem_key, body) -> SubmissionResult
def record_consent(client, referral_ref, idem_key, body) -> SubmissionResult
```

`check_create(body) -> (config, issues)` is the dry run used by `POST /referrals/validate`: step 3 below only, with no idempotency lookup and no writes.

Algorithm for create:

1. `fp = sha256(canonical_json(body))`.
2. Look up an operation by (`client`, `idem_key`):
   - found with the same `fp`: return its current representation (replay, HTTP 200);
   - found with a different `fp`: raise `IdempotencyKeyReused` (422).
3. `result = mapping.engine.build_create(body, config)`. If `result.issues`, raise `ValidationFailed(result.issues)` (422).
4. In one `transaction.atomic()`:
   - insert `Referral` with `primero_case_uuid = uuid5(namespace, client.name + ':' + openchs_referral_id)` and the consent decision, `emergency`, `partial`, `supervisor_consulted` and `confirmed_at` of the envelope. If a referral with this `openchs_referral_id` exists, has no Primero case yet (`linkage_state = pending`) and all its create operations are `cancelled`, that row is reused instead (resubmission, §6.3);
   - insert `Operation` with `status = queued`, `step = create_case`, `next_attempt_at = now()`, `payload_ciphertext = cipher.encrypt(result.payload_bundle)`, the mapping version and hash, and `subform_ids` from the engine;
   - write audit events `referral_submitted` (consent status, lawful basis, authoriser, emergency, partial and the names of required targets still missing, `initiated_by`, `openchs_client`) and `operation_queued`. The audit actor is the initiating agent; the OPENCHS client is in `data.openchs_client`.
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

For updates it holds `{"patch": {"data": {...}}, "readback_fields": [...], "complete_partial_only": [...]}`. Re-referral is refused at intake, so no update bundle carries a referral part.

### 8.3 Mapping configuration (`mapping/config.py`)

- **Validate, then activate. Nothing is hot reloaded.** The runtime (web and worker) uses only the **active snapshot**, held in the database (`GatewayState`: `mapping_active` pointer, immutable `mapsnap:<hash>` snapshots with the YAML and CSV bytes, `mapping_history`). Editing a file on disk, or deploying a new one, changes nothing until `manage.py primero_mapping activate [--file F] --by <user> [--approved-by <user>]` validates it, stores the snapshot, makes it active and audits `config_loaded` with a row-diff summary (counts of rows added, removed and changed only). An invalid file is refused at activation and can never stop a running gateway. Web and worker read the pointer on each use and parse each snapshot once per process, so both always run the same hash.
- `primero_mapping rollback [--to HASH]` re-activates an earlier snapshot (default: the previous one); `primero_mapping history` lists activations and rollbacks. `--by` defaults to the operating-system user, never to a fixed name.
- **Production gate** (`PRIMERO_ENVIRONMENT=production`, the default when `DEBUG` is off): activation is refused unless the `approval` block is complete (`ministry_reference`, `approved_on`, `approved_by`), every approved lookup row carries `approved_by` and `approved_on`, and `--approved-by` is given and differs from `--by` (two-person rule). Production never activates a file by itself: until someone activates, the API answers 503 and the worker claims nothing.
- **Development and tests** (`PRIMERO_MAPPING_AUTO_ACTIVATE`, default on outside production): when nothing is active, the first use activates the configured `PRIMERO_MAPPING_FILE` as `auto-activate`, so the demo and the test suite work unchanged. After that, edits need an explicit `activate` here too.
- A lookup table in the YAML is either an inline dict or a path to a CSV worksheet, relative to the YAML file's directory (§12.3). A loaded CSV row has the same shape as an inline row, so the engine, transforms, drift check and discovery are unaware of the difference. CSV tables carry optional provenance columns (`approved_by`, `approved_on`, `ministry_ref`, `note`); five-column files still load.
- Validated against `schema.json`, then semantically:
  - every lookup referenced exists;
  - every active service has a recipient;
  - update types are known;
  - the deny-list is present;
  - `referral.notes_template` contains `{referral_ref}` and no other placeholder (read-before-refer recognises the gateway's referrals by it, §8.7);
  - **reporter guard:** every rule that writes a reporter field (a target in `reporter_targets`, or a source under `case.reporter*`) must carry `when: not referral.reporter_anonymous`.
- CSV validation errors are reported as `file:line: problem`: duplicate code, `approved` with a blank Primero ID, a Primero ID without an expected label, a bad `approved` value or `approved_on` date, a wrong header.
- `mapping_version` comes from the file, and `mapping_hash` = SHA-256 of the YAML bytes followed by every included CSV's bytes (tables in name order), so editing a CSV changes the hash. Both are stamped on every operation. The drift check re-runs when the hash changes. Raise `version` when changing approved rows, so operations can be traced to a mapping.
- **Ownership of the sections** (change control): the Ministry owns the content that decides what is sent (`approval`, `profiles`, `case_rules`, `lookups`, `services`, `referral`, `consent`, `update_types`, `reporter_targets`, `flags`); the gateway team owns the safety lists (`protected_targets`, `never_send`) and they are never relaxed by a mapping change; operations own tuning (`retry`). All of it is activated the same way.
- **Age:** sent as recorded and never marked estimated. The gateway does not send an `estimated` value (a constant `true` would invent one).
- `manage.py primero_mapping check|activate|rollback|history|worksheet|show` validates the file, manages the active snapshot, exports a table (optionally with every OPENCHS code not yet listed as a blank row) and prints it. It outputs codes, labels and counts only.

A configured route has its own `mapping_active` and `mapping_history` entries keyed by route ID. Snapshots are immutable and shared by content hash. The workbench locks promotion to the route's base hash and records the editor and approver. Accepted operations keep the stored hash when a route activates or rolls back. A bad default mapping pauses the legacy queue while configured routes can still deliver from pinned snapshots.

An optional `lookup_options` entry binds a table to a named source reference set. The `source` name disambiguates identical set names and `version` can pin a particular import. Activation embeds the tree in the immutable snapshot and hashes it with the mapping. Refreshing a source list cannot change an active mapping or a rollback.

### 8.4 Mapping engine (`mapping/engine.py`)

For a table configured with `inherit: true`, the most specific provided code resolves against its own row, then the nearest mapped ancestor. An explicit approved `*` supplies a fallback. An unapproved row blocks resolution. Coverage reports the origin for every source code. Tables without lookup options retain their previous rule semantics and snapshot hashes. Scheduled refresh compares the source's newly fetched vocabulary with covered codes in active mappings. It opens a `reference_drift` alert when a covered code is missing and resolves the alert when the coverage discrepancy clears. Reference versions on active mappings change through reviewed activation. For REST, the engine produces a flat mapped `body` and applies the mapping's safety lists. The connector adds its configured remote ID and validates it against the same lists.

#### 8.4.1 Rule model

Each target field is described by a rule:

```yaml
- target: name_first
  source: case.clients[0].contact_fullname
  transform: split_name.first
  required: true          # gateway refuses to send without it
  when: null              # optional condition: "<path>", "not <path>" or "mapped.<target> has <value>"
```

**Alternative sources.** A `source` may list levels of one coded value, most specific first: `case.cat_id_4|case.cat_id_3|case.cat_id_2|case.cat_id_1`. The most specific level that holds a value (not blank, not an `unset_values` entry) and has an approved row is the one mapped, so a sub-category with no row of its own takes its parent's row: the table needs rows only for the categories that map differently from their parent. When no level maps, an approved **fallback row** (`"*"`, for example `"*": {primero_id: other, expected_label: Other}`) takes the value; the fallback is optional, per table, approved like any row and drift-checked. Without one the referral is held as `unmapped_value`, and the issue names the most specific level present. When no level holds a value, a required target is reported on the last (least specific) path. On an update, every path of such a rule is an updatable key.

**Conditions on a mapped value.** `when: "mapped.<target> has <value>"` applies a rule only when an earlier rule mapped `<target>` to `<value>` (or, for a list, a list that contains it). It fills "If other, please specify" text only when the coded field came out as Other, for example `{target: protection_concerns_other, source: "case.cat_name_4|case.cat_name_3|case.cat_name_2|case.cat_name_1", transform: trim, when: "mapped.protection_concerns has other"}`. The check refuses a condition on a target that no earlier rule maps. Like any rule with a condition, it is applied on create only.

**Transforms** are pure functions in `transforms.py`:
- `trim`, `split_name.first|middle|last`;
- `epoch_or_iso_to_date[:<IANA zone>]`, `age_from_value`, `digits_only`;
- `lookup:<table>`, `multi_lookup:<table>`;
- `constant:<value>`, `bool`;
- `location_code`;
- `note_entry` (builds a subform row with a gateway `unique_id`).

A transform returns a value or raises `InvalidValue` or `UnmappedValue`, whatever the input (a fuzz test covers every transform with `None`, numbers, lists, dicts, very long strings, emoji, NUL bytes and lone surrogates); it never raises anything else and never invents a value. A blank name gives no value (`split_name.*` return nothing), so a required name that is blank is the field issue `required`, never a crash or a made-up name. Text transforms normalise to Unicode NFC and remove control characters (NUL, escapes, lone surrogates), keeping ordinary whitespace. Digits are ASCII only.

`epoch_or_iso_to_date` reads an epoch as an instant and returns its calendar date in the rule's time zone (default `Africa/Maseru`, UTC+2 and no daylight saving, so local midnight stays on its own day; the Lesotho mapping names the zone explicitly and the loader refuses an unknown zone). An ISO string keeps its literal date. A date in the future or before 1900-01-01 is `invalid_date`. The engine also refuses a child whose `age` and `date_of_birth` differ by more than one year (field issue `age_dob_mismatch` on the age source, no values): only the agent knows which one is wrong.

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
| Consent | `consent_for_services` and `disclosure_other_orgs` are true only when `consent.status = given`. `legitimate_basis` is `[consent]` or `[vital_interests]`. `vital_interests` is valid only when consent is not `given` and requires `supervisor_authorised_by`; the referral then sets `consent_overridden: true` (a Primero referral field, T-04), and never otherwise. Inconsistent combinations are 422 with field codes (§6.3) |
| Partial referral | Required targets come from `profiles.partial` (fallback: `profiles.emergency`). Standard-profile targets still missing are reported as `partial_missing` (names only) for the audit |
| Emergency | `referral.emergency` selects the `emergency` profile and is stored on the referral and in the audit |
| ABR ID | Structure re-validated (12 digits, first 0/1, seventh 1/2); a sex mismatch is warned in OPENCHS and recorded. Target field set in the mapping file |
| Reference back to the helpline | `other_org_reference_no` = OPENCHS case ID, so Ministry users and reconciliation can recognise our case |
| Never sent | `never_send` deny-list paths (case plan, recordings, attachments, file links, tokens) are checked on the final payload |
| Ministry-owned fields | For updates, a `protected_targets` list (status, workflow, owner, assignments, approvals, referral/transfer fields) can never be written |
| Identity fields | Child identity targets (name, sex, age, date of birth, estimated, and every required-profile target) are written only by `complete_partial`, which lists them under `complete_partial_only` in the payload bundle so the executor fills them only while empty. Other update types get `complete_partial_only` (§6.3) |

#### 8.4.4 Lesotho-specific constraints the mapping must handle

These come from the Lesotho instance's configuration and shape the Lesotho mapping file:

- **Required child fields in Primero forms:** `name_first`, `name_last`, `sex` (`male`, `female`, `other`) and `age`. The gateway marks them `required` in the standard profile, so a referral missing them is rejected at intake with a clear message, never filled in. The API itself does not enforce them (T-07, §18). Age is sent as recorded and is never marked estimated.
- **Protection-concern IDs carry rewritten labels.** For example, `neglect` is labelled "Mental Health Issues" and `abandonment` "Domestic violence". The code table therefore stores, for every row, the Primero ID **and the expected label**. The drift check (§8.4.5) refuses to send if a label no longer matches.
- **Locations** have two working levels (10 district-level and 78 sub-district entries) and use location codes. Village and community council are separate free-text fields.
- **Narrative as a case note.** The helpline narrative is written to `notes_section` (one note with subject "Helpline report"), so the integration role needs write access to the notes form.
- **ABR ID.** The Lesotho form has no dedicated ABR ID field. The value goes to `other_id_no` with `other_id_type` "Birth registration number (ABR)", so it is never read as a national ID. Leading zeros are kept.
- **No "Child Helpline 116" value** in the source-of-referral options, so no source-of-referral constant is sent. The referral note names Child Helpline 116.

**OPENCHS source conventions** (observed on the OPENCHS test instance):

- **Codes, not labels.** Code tables are keyed by OPENCHS category IDs:
  - sex: `contact_sex_id`, under the "Gender" root 120, where `121` is Male and `122` is Female;
  - the case category path: `cat_id_0` (case type), `cat_id_1` (main category) and `cat_id_2` to `cat_id_4` (sub-categories), for example `362263` "^Abuse^Physical Violence". One category path per case; the most specific level present is mapped (§8.4.1).
  OPENCHS also sends labels (`contact_sex`, `cat_1`), but labels can be edited, so they are never used for mapping.
- **`0` means "not recorded"** in OPENCHS ID, age and date-of-birth fields. The mapping lists `unset_values: ["0"]`, and such values are treated as absent: never sent as age 0 or a 1970 birth date. A required field holding `0` is reported as `required`.
- **Gender codes with no Primero equivalent are held, not guessed.** "Unknown" (`361948`) and "Hermaphrodites" (`361947`) have no row value, so a referral carrying one is held as `unmapped_value`.
- **Categories without their own row**, information-inquiry categories included, take "Other" through the `*` row (§8.4.1). The case note carries the detail.
- **Service codes** are Primero's own service-type IDs. The Lesotho mapping holds all 23 Lesotho services; OPENCHS reads them from `GET /services`. The recipient user of each service is set per environment at deployment.
- **ABR ID** sits on the OPENCHS client record (`abr_id`, issuer `NICR`) and is sent as `referral.abr_id`.

`scripts/openchs_send_referral.py` is a reference OPENCHS-side client that builds this request from a live OPENCHS case.

#### 8.4.5 Drift check (`mapping/drift.py`)

`primero_check --drift`, the status page ("Run drift check now") and the worker run the check. The worker runs it every `PRIMERO_DRIFT_CHECK_MINUTES`, and within a minute of the mapping file changing. The check reads forms, lookups, locations and the account's refer-to user list, never case data.

| Finding | Scope: holds only | Blocks when | Otherwise |
|---|---|---|---|
| `module_missing`: the module has no case forms | everything (global) | always | n/a |
| `field_missing`: a rule, consent or reference target is not a field of the module's case forms | operations whose mapped payload carries that field (`target`) | always | n/a |
| `option_missing`: a lookup row's `primero_id` is not an option of its target field (options come from the field's own `option_strings_source`: a lookup, inline options or `Location`) | operations whose payload carries that option value (`option`) | the row is approved | warning |
| `label_changed`: the option's label differs from `expected_label` (whitespace and case ignored) | as `option_missing` | the row is approved | warning |
| `option_missing` on the consent basis field (`consent`, `vital_interests`) | operations whose payload carries that basis (`option`) | always | n/a |
| `recipient_missing` / service type not an option | creates for that service that have not been referred yet (`service`) | the service is active | warning |
| `primero_required_unmapped`, `options_unverifiable`, `recipients_unverified` | none | never | warning |

**A finding blocks only what it affects.** Every finding carries a scope and a key (the target field, `target=option value`, or the service code). The worker decides at execute time, after it has claimed and decrypted an operation and before it reads or sends anything: it compares the stored findings with what the operation would send (the field names and option values in its payload; for a create that is still at `create_case` or `refer`, its service). An affected operation goes to `needs_action: mapping_drift` with the findings that hold it (names and codes only) and is audited as `needs_action` with the `emergency` flag; the usual `needs_action` alert opens, an emergency referral is also logged at error level, and nothing is held silently. `last_error_class` is left as it was, so an operation that was waiting for reconciliation still reconciles before anything is resent. An operation that no finding affects is sent as usual, an update never waits for a service finding, and a later operation of a held referral waits behind it as for any `needs_action` (§11.3).

Only global findings stop all claiming: a missing module, a stored result without scopes (written before they existed), or more blocking findings than the stored limit. Primero being unreadable or refusing the account does not change the stored result; authentication is the circuit breaker's concern (§10.4).

Every drift run (scheduled, from the status page or `primero_check --drift`) queues again the held operations whose findings are no longer reported, audited as `requeued_after_drift` with the alert closed; operations whose findings remain stay held. A resumed operation is checked again when it is claimed.

The result is stored in `GatewayState` key `drift` and shown on the status page and in `/health` (`drift: ok / blocked / not_checked`). A blocking result opens a `config_drift` alert and audits `config_drift`; `/health` reports `blocked` for any blocking finding. The next passing check resolves the alert and audits `config_loaded` (`reason_code: drift_cleared`). If Primero cannot be read, the previous result stands.

`primero_discover` reads the same endpoints and writes a Markdown description of the instance: case fields, option lists, locations, recipients, draft mapping rows with `primero_id` and `expected_label` filled in, and the drift findings for the current mapping. It is used to fill in the mapping when a new environment is connected, and it changes no state.

#### 8.4.6 Mapping workbench

Django admin lists reference versions, shows how each source code resolves, and filters to unmapped codes. An editor chooses a tree and a discovered destination option, then confirms each edit with an approval reference. The dry run uses synthetic create and update envelopes and shows the proposed bodies and issues without sending them. The submitted draft must match the successful checks for its enabled operations, cover each configured reference tree, and be based on the current active snapshot. REST checks include required fields, types, enums, read-only fields and closed request objects at the top level. Dry-run evidence is tied to the mapping hash and approved REST schema metadata. Operators still verify nested values and complete remote behavior during acceptance. Production activation requires a separate approver and uses the existing snapshot history and audit trail.

Editors can also upload or paste synthetic create and update samples. Each draft keeps one encrypted sample per operation with a one-day expiry. The field picker displays source paths and types without values, and excludes protected destination fields. Field suggestions compare names and types. Value suggestions compare labels. Suggestions require confirmation or dismissal before submission. The draft shows its diff against the active mapping and supports YAML import, export and rollback to a version in activation history.

The staff-only workbench is at `/admin/primero/workbench/`. Its draft endpoint at `/<draft-id>/api/` uses Django sessions, CSRF protection and the same draft service. Assign `primero-mapping-viewers`, `primero-mapping-editors` or `primero-mapping-approvers` to staff accounts. Draft edits, preview runs, submissions and reviews write audit events with a draft ID and action only.

#### 8.4.7 Lookup IDs: approved code tables, not per-post queries

The contract (#38, AC8) says the gateway queries CPIMS+ for lookup IDs. The gateway meets the aim of that clause, that every coded value on a case is one Primero really offers, with approved, versioned code tables that the drift check compares with Primero's live configuration. It does not query Primero for each post.

**Why per-post lookups were not chosen.**

| Reason | Consequence of a per-post lookup |
|---|---|
| Unapproved values could be sent | Matching an OPENCHS value to a Primero option by name finds *a* match, not the *approved* one. The Lesotho lookups reuse stock IDs with rewritten labels (§8.4.4), so a name match can put a wrong concern on a child's case (DD-08) |
| No human approval | Each row is approved (`approved_by`, `approved_on`) and a second person activates the mapping (§8.3). A lookup at send time has no approver and leaves no reviewed record of what was sent |
| Latency and failure coupling | Every post would wait for extra reads of Primero, and a slow or refused read would fail a referral that is otherwise valid. Intake would depend on Primero being up, which DD-02 and DD-13 exist to avoid |
| Not repeatable | The same input could map differently on two days. The mapping version and hash stamped on each operation (§8.3) could no longer explain what was sent |

**How the live check works** (`mapping/drift.py`, `connectors/primero/schema.py`; findings in §8.4.5):

1. The check reads, with the integration account and never case data: the case forms of the mapping's module (`GET /forms`), the lookups (`GET /lookups`), the locations (`GET /locations`) and the refer-to user list (`GET /users/refer-to`). Lookups and locations are read with `order_by=id` (§7.2). A refused location or refer-to read (403 or 404) is recorded as unverifiable, not as drift.
2. For every lookup rule it takes the option list of the target field from the field's own `option_strings_source` (a lookup, inline options or `Location`) and checks each code-table row: the row's `primero_id` must be an option (`option_missing`) and its label must equal `expected_label`, ignoring case and spacing (`label_changed`). It also checks that every mapped target is a field of the module, that the consent basis options exist, and that each active service's service type and recipient exist.
3. A finding on an approved row or an active service blocks; the same finding on an unapproved row is a warning. A blocking finding holds only the operations that carry the drifted field or option, at execute time, as `needs_action: mapping_drift` (§8.4.5). Nothing is sent with a value Primero no longer offers.
4. It runs on the worker's first pass if the last check is older than `PRIMERO_DRIFT_CHECK_MINUTES` (default 60), then at that interval, and within a minute after the active mapping's hash changes, which is when a new mapping has been activated. A person can run it at once with `primero_check --drift` or from the status page. Before the first check has run there are no findings, so nothing is held on its account; run `primero_readiness` before go-live (§14.6). `primero_discover` fills `primero_id` and `expected_label` for new rows from the same reads.
5. If Primero cannot be read, the previous result stands and the check is tried again next time.

#### 8.4.8 Supporting-material indicator

The indicator that supporting material exists is **never sent**. No mapping rule writes it, and the mapping files carry `flags.supporting_material_indicator: false` (§12.3), which nothing reads to switch it on. It stays omitted until all five SCOPE-003 conditions are proven and the Ministry names the target field. It is documented in this section, in [KNOWN_GAPS.md](KNOWN_GAPS.md) section 7 and in the mapping schema (§12.3); [FIELD_MAPPING.md](FIELD_MAPPING.md) lists no row for it.

### 8.5 Create Referral executor (`worker/executors.py`)

Step machine; the `step` column is persisted after each successful step. **`refer` is always "read, then write"**: Primero has no uniqueness check on referrals (a repeated POST creates a second referral, a second alert and a second notification), so the step first lists the case's referrals and sends the POST only when ours is absent. This holds on every entry path: a fresh create, a 409 after a restore, a retry, an operator resolve.

| Step | Call | On success | On 409 | On other failure |
|---|---|---|---|---|
| `create_case` | `create_case(uuid, case_data)` (204) | linkage `case_created` → `refer` | `get_case` verifies our reference field → `refer` (which reads the referral list before sending); else `needs_action: uuid_conflict` | Classify (§10) |
| `refer` | `list_referrals(uuid)`, then `refer_case(uuid, referral_data)` (200) | linkage `referred` → `fetch_display_id` | n/a | A 422/400 → `needs_action: referral_refused` (the case exists; fix the recipient or consent). **Any 5xx or timeout on the POST, 502-504 included, is uncertain**: reconcile (§8.7), never resend |
| `fetch_display_id` | `get_case(uuid, fields=[case_id_display])` | Store the display ID → `done` | n/a | **Not blocking:** go to `done` |

**Read-back and the refer step.** `create_case` is complete only when the read-back (§7.4) shows every mapped field saved. If Primero dropped fields the role cannot write, the case exists but the step does not advance: the operation is held as `needs_action: fields_not_saved` (detail: field IDs) before any referral is made. A referral of a case that is missing mapped data (consent flags, identity, protection concerns) would put an incomplete case in front of the Ministry, which is worse than a held one, so the gateway never refers such a case. After the role is fixed the operator retries: the create now answers 409 on our own UUID, and because an earlier attempt at this step recorded `fields_not_saved`, the worker writes the create body again as a PATCH (scalars are set, subform rows merge by `unique_id`, so it is idempotent) and reads it back; only then does it continue to `refer`, and a role that still drops fields holds it again. A 409 with no such earlier attempt (restore, replay) is not compared, so later edits by the Ministry can never raise a false alarm; the re-write happens only for a case that was never referred. A PATCH update whose read-back shows dropped fields is held the same way and retried the same way (the PATCH is idempotent).
| `done` | n/a | `status = delivered`, `completed_at`, payload nulled, audit | | |

Every Primero call first renews the lease and checks ownership (§11.2). Unexpected exceptions park the operation as `unresolved` and count toward the poison guard (§10.4); an unreadable payload is `needs_action: payload_unreadable`.

### 8.6 Send Update executor

| Update type | Primero call | Notes |
|---|---|---|
| `supplementary_information` | `PATCH` adding a note row (`unique_id` from `subform_ids`) | Narrative additions |
| `complete_partial` | `PATCH` setting mapped fields | **Never overwrites a value a Ministry user already entered.** At send time the executor reads the current values and drops every scalar target that is non-empty in Primero; the dropped count is audited (`reconciled`, reason `kept_existing_values`, `count`). If nothing is left the operation completes without a PATCH. The engine's `complete_partial_only` list (identity fields) is guarded the same way for any update type |
| `correction` | `PATCH` with a correction note plus approved field corrections | May overwrite non-identity fields (its `reason` is required and recorded as a note); never changes case status |
| `re_referral` | refused at intake (`disabled` on Lesotho, `not_supported` where a mapping enables it) | |

Consent: an update may carry the current `consent`; withdrawn or declined consent refuses it at intake unless the basis is `vital_interests` with a named supervisor (§8.4.3). The consent state stored on the referral wins, and the executor **re-checks it immediately before sending the PATCH** (`consent_blocks_updates`): if it now blocks, the operation is cancelled (audit `cancelled`, reason `consent_withdrawn`) and nothing is sent.

Idempotence: a PATCH is idempotent by `unique_id` (confirmed from source), so a repeat after a lost response merges instead of appending, provided every row carries a client lowercase-hex UUID. The client makes a row without one impossible to send. `last_updated_at` and the audit log change on each replay, so reconciliation compares row ids, not timestamps.

Ordering: an update is claimable only when every earlier operation of the same referral is terminal (§11.3).

### 8.7 Reconciler (`worker/reconcile.py`, `worker/executors.py`)

| Uncertain step | Check | Found | Not found | Check failed |
|---|---|---|---|---|
| `create_case` | `get_case(uuid)` | Verify our reference field → continue at `refer` | Resend create with the **same** UUID | Stay `unresolved`; repeat the check on the retry schedule (§10.4) |
| `refer` | `list_referrals(uuid)` | Our referral present → `referred`, continue | Resend refer (once) | as above |
| `patch` | `get_case(uuid, fields=…)`: our row `unique_id`s present; for guarded fields, non-empty | `done` | Resend the same PATCH | as above |

**Matching our own referral (refer):** recipient (`transitioned_to`) and `service` and the exact `notes` text. The notes template carries the gateway's `referral_ref`, which is unique per referral, and the transitions list exposes `notes` (confirmed from `_transition.json.jbuilder`), so this is the narrowest reliable match. After a gateway database restore the resubmission gets a new `referral_ref`, so notes that match the template with any gateway `referral_ref` (`LSR-` + ULID, nothing before or after) also count as ours: the case UUID is per OPENCHS referral and a case gets at most one gateway referral (§6.3). If re-referral is added, this rule must change to a marker that is per referral and survives a restore. A referral to the same user and service with different notes belongs to someone else and does not match. If matching referrals exist but none exposes notes (a role that cannot see them), nothing is guessed: `needs_action: reconcile_ambiguous`. Primero's `type_of_export` or `transitioned_by` are not used because they cannot tell two of our own referrals apart.

Each decision writes an audit event `reconciled` with `{step, reason_code}`.

If the integration role is not allowed these reads, `PRIMERO_RECONCILE_MODE=assisted` sends `unresolved` operations to the admin queue. An operator confirms the outcome with a reason and evidence reference (§8.10). In `assisted` mode the claim query does not include `unresolved`, so the worker never reads Primero to decide and never resends an uncertain step; leases that expire still become `unresolved` and the `unresolved_stuck` alert still fires.

### 8.8 Primero client (`client/`)

```python
class Authenticator:                      # BasicAuth | SessionAuth | BearerAuth, chosen by PRIMERO_AUTH_MODE
    def headers(self) -> dict             # raises AuthError("auth_paused") while paused after a refusal
    def on_unauthorized(self, retried) -> bool   # re-login once where meaningful, else pause
    def logout(self) -> None              # no-op: DELETE /tokens would end every other session

class PrimeroClient:
    def create_case(self, uuid, data) -> CreateResult       # CREATED (204/200) | EXISTS (409); module_id mandatory
    def refer_case(self, uuid, data) -> dict                # whitelisted params, returns the transition
    def patch_case(self, uuid, data) -> None                # refuses subform rows without a lowercase-hex unique_id
    def get_case(self, uuid, fields) -> dict | None         # None on 404; unreadable fields are omitted
    def list_referrals(self, uuid) -> list[dict]
    def get_forms(self); get_lookups(self); get_locations(self); get_referral_recipients(self)  # record_module_id sent
    def probe(self) -> None                                 # GET /primero, unauthenticated
```

- Every call goes through `_request()`, which adds the credentials, repeats **once** after a 401 where a re-login is meaningful, otherwise pauses and raises `AuthError`, and classifies failures into the `PrimeroError` hierarchy (§10.1). Each error carries `circuit_signal`: true only for connection failures, timeouts and 502-504.
- The client takes and returns plain data and knows nothing about Django models.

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
  - intake: `referral_submitted`, `update_submitted`, `validation_rejected`, `operation_queued`, `consent_recorded`;
  - delivery: `step_succeeded`, `attempt_failed`, `retry_scheduled`, `marked_unresolved`, `reconciled`, `delivered`, `needs_action`, `failed`, `verification_mismatch`;
  - operator actions: `manual_retry`, `revalidated`, `manual_resolve`, `cancelled`, `requeued_after_outage`, `requeued_after_drift`;
  - circuit and outage: `auth_paused`, `circuit_opened`, `circuit_closed`, `outage_recovered`;
  - configuration: `config_loaded`, `config_drift`, `mapping_workbench`, `connection_config`, `reference_connection`;
  - callbacks: `callback_enabled`, `callback_secret_rotated`, `callback_disabled`, `callback_secrets_reencrypted` (by the operator, with `client_name`; `url_host` is the host of the callback URL, never the full URL, and no secret is ever recorded);
  - security and retention: `client_key_created`, `client_key_revoked`, `auth_failed`, `admin_login_failed`, `payload_keys_rotated`, `operator_created`, `admin_viewed`, `audit_viewed`, `purge_run`, `purge_checkpoint`;
  - progress: `progress_changed` (§8.12).
- `retry_scheduled` is written by the worker when an automatic retry is scheduled (data `step`, `attempt_no`, `duration_seconds`). `audit_viewed` is written when staff open the audit list (`reason_code` `list`) or one event (`reason_code` `detail` and `event_id`), with the staff user name and no case content. `attempt_started` is defined but nothing writes it: each attempt is recorded by its outcome instead.
- **Contract events and what records them:**

| Contract event | Audit event | Notes |
|---|---|---|
| initiate, confirm | `referral_submitted` | Fields `initiated_by` and `confirmed_at` |
| submit | `operation_queued`, with `referral_submitted` or `update_submitted` | Written in the intake transaction |
| acknowledge | `delivered` | Primero accepted the last step |
| fail | `attempt_failed`, then `failed` | `failed` when the retry budget is used |
| retry | `retry_scheduled` (automatic), `manual_retry` (operator) | |
| manual action | `manual_retry`, `manual_resolve`, `cancelled` | With a reason code and the operator |
| reconcile | `reconciled` | Step and reason code |
| update | `update_submitted` | Update type and `initiated_by` |
| configuration change | `config_loaded` | Mapping activation, with row counts only |

- Consent and lawful-basis keys (`consent_status`, `previous_consent_status`, `lawful_basis`, `authorised_by`, `recorded_by`, `emergency`, `partial`, `supervisor_consulted`, `confirmed_at`, `initiated_by`, `openchs_client`, `cancelled_count`, `partial_missing_count`, `partial_missing_targets`) are allow-listed: metadata only, never case content or values.
- Tamper evidence: besides the hash chain, a trigger rejects `UPDATE` and `DELETE` on the table; see §5.2 and §13.3. The purge job calls `allow_purge()` inside its own transaction.
- `audit/verify.py` walks the chain and reports the first broken link (`primero_check --audit`).
- `audit/redaction.py` provides `RedactingFilter`, attached to the `primero` and `requests`/`urllib3` loggers. It masks `Authorization`, `password`, `token`, and any dict/JSON content, and refuses to emit request or response bodies.

### 8.10 Admin and operator actions (`admin.py`)

- Access needs staff status plus a group: `primero-viewers` may look only; `primero-operators` may also run the audited actions and the status-page tests (`primero_operator <name> [--viewer]`). Behind nginx protection (allow-list / SSO / 2FA at the proxy). Passwords need 12+ characters and pass Django's validators; sessions end after `ADMIN_SESSION_MINUTES` (30) of inactivity or when the browser closes. Failed admin logins are audited (`admin_login_failed`, user name only) and raise an `admin_login` alert at the threshold. Operator commands record the OS user or `--by`, never a fixed name.
- **Audit trail visibility:** the audit trail is visible only to staff in the `primero-operators` or `primero-viewers` group (or superusers). Each opening of the list or of one event is itself recorded as `audit_viewed` with the staff user name and no case content. Events cannot be added, changed or deleted through the admin.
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
        run_due_jobs()                       # sweeper, alerts, drift (single-run via JobRun lock)
        if gateway_paused(): sleep(poll); continue
        limit = circuit.claim_limit()        # closed: batch; half-open: 1 (one tester only); open: 0
        repeat up to limit: claim(1) then process(op)   # one at a time: each lease starts with its own processing
    remove heartbeat                     # no logout: DELETE /tokens would end every other session (§7.1)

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
| `LeaseSweeper` | every tick | `sending` whose lease expired more than `PRIMERO_LEASE_GRACE_SECONDS` ago → `unresolved` (never back to queued); after `PRIMERO_POISON_MAX_EXPIRIES` expiries or crashes → `needs_action: poison_operation` |
| `CircuitProbe` | While the circuit is open: starts at `PRIMERO_CIRCUIT_COOLDOWN_SECONDS` and doubles up to `PRIMERO_CIRCUIT_PROBE_MAX_SECONDS`, with full jitter; after an auth refusal no sooner than `PRIMERO_AUTH_PAUSE_SECONDS` | `GET /api/v2/primero` (public, tiny; `/forms` ignores `per` and would download every form); success moves the circuit to half-open (§10.4) |
| `OutageRecovery` | When the circuit closes | Resets `retries_used` for waiting operations, re-queues operations that failed with a transient error during the outage, closes the `primero_outage` record (§10.6) |
| `CallbackDispatcher` | 5 s | Not part of the worker: the `callbacks` service (`primero_callbacks --loop`, `PRIMERO_CALLBACK_POLL_SECONDS`) sends due rows of `primero_callback_outbox` (§6.4) |
| `AlertEvaluator` | 60 s | Evaluates the §14.4 rules; opens or resolves alerts; sends notifications |
| `DriftCheck` | 60 min | §8.4.5 |
| `DisplayIdBackfill` | 5 min (`PRIMERO_DISPLAY_ID_BACKFILL_MINUTES`) | Not part of the worker: the `scheduler` service (`primero_scheduler`) fills missing display IDs (§10.6) |
| `ProgressPoll` | 60 min (`PRIMERO_PROGRESS_MINUTES`), only when `PRIMERO_PROGRESS_ENABLED` | Not part of the worker: the `scheduler` service reads referral and case status of delivered referrals (§8.12) |
| `Purger` | Daily at `PURGE_HOUR_UTC` | Not part of the worker: the `maintenance` service runs `primero_purge` as `gateway_maint` (§16.6) |

**Graceful shutdown:** finish the current operation, do not claim new ones, release nothing (leases expire naturally) and exit 0. There is no logout call (§7.1).

### 8.12 Case progress poller (`services/progress.py`)

Helpline agents see whether a delivered referral was taken up. The poller reads two statuses from Primero and nothing else: the status of the gateway's own referral transition (`in_progress`, `accepted`, `rejected`, `done`, `revoked`) and whether the case is `open` or `closed`. It never stores, returns or logs notes, rejection reasons or any other case content. It is read-only toward Primero and **off by default** (`PRIMERO_PROGRESS_ENABLED`): UNICEF must approve it first (OD-01, §18.2).

- **Schedule:** the `scheduler` service (`primero_scheduler`) runs the job `progress_poll` every `PRIMERO_PROGRESS_MINUTES` (default 60; 0 disables) only when the feature is enabled, claimed through a `primero_job_run` row. `primero_progress [--batch N] [--dry-run]` is the manual form.
- **Candidates:** referrals whose create operation is `delivered` within the last `PRIMERO_PROGRESS_STOP_DAYS` (default 365), that are not final: a referral `rejected` or `revoked`, or a case `closed`, is no longer read. A referral `done` with the case still open keeps being read until the case closes. Ordered by `progress_checked_at` (never read first), then `created_at`; at most `PRIMERO_PROGRESS_BATCH` (default 50) per run.
- **Reads:** `GET /cases/{uuid}/referrals`, then `GET /cases/{uuid}` with the field `status` only. The gateway's own transition is the one whose notes equal the mapping's `notes_template` with this referral's `referral_ref`; failing that, notes matching the template with any gateway reference (a resubmission after a gateway database restore carries a new reference for the same case, §10.8). Transitions made by other users are ignored. Of several matches the latest `created_at` counts. No match is counted as `referral_not_found` and leaves the referral status unchanged; a missing case is counted as `case_missing`. A status value outside the lists above is ignored.
- **Storage:** a conditional update of the four `progress_*` columns on `primero_referral` (§5.1). `progress_checked_at` is set on every read; `progress_changed_at` and one audit event `progress_changed` (actor `system`, data `referral_status` and `case_status` only) only when a status changed.
- **Delivery to OPENCHS:** a change is visible in the `progress` object and `business_status` of the status bodies (§6.3). The trigger of §5.2 writes one `primero_status_event` row with `kind = progress` (the `change` field of the feed item) and, for a client with the callback enabled, one outbox row (§6.4), in the transaction of the update. A read that finds nothing changed writes neither.
- **Safety:** nothing is read unless the circuit is closed, and a run stops at the first Primero error, so a recovering Primero is not polled (as for the display-ID backfill, §10.6). The run result (counts) is kept in `primero_job_run`.
- **Mock Primero:** `PUT /mock-primero/api/v2/_progress` with `{"case_id", "referral_status", "case_status"}` sets the status of the gateway's transitions on a case and the case status. It exists for development and tests only.

**REST status read-back.** An approved REST connection opts in with `status_path` containing `{remote_id}`,
`status_json_path` identifying the returned status, and `status_map` mapping partner strings to
`not_confirmed`, `awaiting_acceptance`, `accepted`, `rejected`, `completed` or `revoked`. The scheduler
uses the same interval, batch cap and age window per participating destination and only polls while its
circuit is closed. The terminal statuses are `rejected`, `completed` and `revoked`. A status missing from
the response or map becomes `unmapped` and raises a referral-scoped alert. A missing remote record preserves
the previous status. Only the gateway status and timestamps are stored and sent to the source. Changes use
the same transactional event and callback path as Primero.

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
    Note over W,P: credentials on each request (Basic), never DELETE /tokens
    W->>P: POST /cases {data.id = UUID}
    P-->>W: 204
    W->>D: TX: step = refer, linkage = case_created, attempt row
    W->>P: GET /cases/UUID/referrals (ours already there? no: send)
    W->>P: POST /cases/UUID/referrals
    P-->>W: 200 (the transition)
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
    W->>P: GET /cases/U/referrals (never POST before reading)
    W->>P: POST /cases/U/referrals (only if ours is absent)
```

The same applies to a lost or 5xx response on the referral POST (504 after commit included): the operation becomes `unresolved`, the referral list is read, and the POST is repeated only if a referral with our recipient, service and notes is absent. Primero would otherwise create a second referral.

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

Before every Primero call the worker renews the lease with `UPDATE … WHERE lease_owner = :me AND status = 'sending' AND lease_until > now()`; zero rows means the lease is gone and the worker stops **before** sending. If a guarded result update affects zero rows, the sweeper moved the operation to `unresolved` meanwhile; the worker stops and reconciliation takes over.

---

## 10. Error handling, retries and outage recovery

### 10.1 Exception hierarchy (`client/errors.py`)

```
PrimeroError                 # carries http_status, Primero's `status`, field (JSON pointers), retry_after, circuit_signal
├── TransientError           # retry on schedule
│   ├── ConnectFailed        # DNS, refused, connect timeout, TLS handshake: request never sent   [circuit_signal]
│   ├── ServerUnavailable    # 502, 503, 504, or a failed read on an idempotent call              [circuit_signal]; a plain 500 on a read is not
│   └── RateLimited          # 429 (Retry-After): the server is up                                [never a circuit signal]
├── PermanentError           # never retried automatically
│   ├── BadRequest           # 400; also raised locally for module_id missing or a subform row without unique_id
│   ├── Forbidden            # 403
│   ├── NotFound             # 404 on refer/patch
│   └── Unprocessable        # 422 (field = JSON pointers or field name)
├── AuthError                # 401 after at most one re-login, or paused after a refusal
├── ConflictError            # 409 on create → reconcile
└── UncertainError           # on POST/PATCH: timeout or reset after sending, or ANY 5xx (502-504 included)
                             # [circuit_signal only for timeouts, resets and 502-504; a plain 500 is not]
```

### 10.2 Classification and action

| Condition | Class | Operation result | Agent sees |
|---|---|---|---|
| Connect failure (nothing sent), 429 | Transient | `retry_wait`, next attempt after the retry schedule (`retries_used` + 1, §10.4); after the last → `failed` + alert. A connect failure counts toward the circuit; if it opens, the operation waits with no retry consumed (§10.4). 429 never counts toward the circuit | Queued, then Failed only if Primero is otherwise working |
| 502/503/504, timeout, reset **on a read** | Transient | As above; counts toward the circuit | Queued |
| **Any 5xx or timeout on POST/PATCH** (502-504 included) | Uncertain | `unresolved` → reconcile, never a blind resend. 502-504 and timeouts also count toward the circuit; a plain 500 does not (it is usually one bad payload) | Needs Action until resolved |
| 400, 403, 404, 422 | Permanent | `needs_action` with code and field. Never counts toward the circuit; a definite answer proves Primero is reachable and closes a half-open circuit | Needs Action |
| 401 | Auth | `retry_wait` (attempt not counted); circuit opens with reason `auth` and **pauses probing for the lockout window** (§7.1); alert | Queued |
| 409 on create | Conflict | Verify our reference, then continue at `refer` (which reads first) | Sending / Needs Action |
| Mapping/config invalid at send time | Config | `needs_action: config_*`; drift block (§8.4.5) if systemic | Needs Action |
| Unexpected Python exception | Uncertain (unknown whether anything was sent) | `unresolved`, audited `unexpected_error`; counts toward the poison guard | Needs Action |
| Payload cannot be decrypted | Permanent | `needs_action: payload_unreadable` | Needs Action |

Retries and outages are handled in two layers, described in §10.4.

### 10.3 Needs Action codes

| Code | Meaning | Fix |
|---|---|---|
| `validation_<field>` | Primero 422 on a field | Correct in OPENCHS, resubmit (new operation) |
| `unmapped_value` | Value has no code-table row | Add the row in the mapping (reviewed), then re-validate |
| `config_missing_target` | A required target (e.g. the ABR ID field) is not configured | Configure, redeploy, re-validate |
| `referral_refused` | Case created, refer step refused (e.g. recipient) | Fix the recipient in the mapping, retry (resumes at `refer`) |
| `uuid_conflict` | 409, but the existing case is not ours | Investigate with Primero; operator action |
| `forbidden` | 403 | Role/permission fix in Primero, then retry |
| `not_found` | 404 on refer/patch | Investigate linkage; operator action |
| `reconcile_ambiguous` | A referral to our recipient and service exists but its notes are not readable, so it cannot be told from ours | Check in Primero; operator confirms exists or absent |
| `poison_operation` | The operation expired its lease or crashed `PRIMERO_POISON_MAX_EXPIRIES` times | Investigate the worker log; operator confirms the outcome. Parked so it cannot loop forever |
| `payload_unreadable` | The stored payload cannot be decrypted (key missing or changed), or it is bound to another operation or case (detail `binding`, §13.2) | Restore the key, or resubmit from OPENCHS |
| `fields_not_saved` | Primero accepted the write but the read-back shows fields it did not keep (the integration role cannot write them), after a create or a PATCH | Fix the role or the form permissions in Primero, then retry. A held create is never referred; the retry writes the fields again and verifies before it refers (§8.5) |
| `mapping_drift` | A drift finding affects what this operation would send (§8.4.5) | Fix the Primero configuration or the mapping; the operation is queued again by the next drift run that no longer reports the finding |
| `consent_withdrawn` | Consent was withdrawn or declined after a create had already made a Primero call, so the next step (`refer`) was not taken (§11.5) | An operator decides with the Ministry; delivered data is never recalled |

### 10.4 Retry model

The gateway separates two kinds of trouble, because they need opposite handling:

- **An operation fails while Primero is otherwise working** (for example one request times out or receives a 503). That operation is retried on its own schedule.
- **Primero, or the network to it, is down.** Every operation would fail the same way, so sending individual retries only burns their budgets and ends with good referrals marked Failed. The gateway instead stops sending altogether, waits, probes, and resumes when Primero is back.

#### Layer 1: Per-operation retries

| Item | Rule |
|---|---|
| Trigger | Transient failure while the circuit is closed |
| Schedule | Retry after exactly 1, 5, 30 and 120 minutes (mapping file `retry.intervals_minutes`; four retries), measured from the failed attempt. `retry.jitter: true` in the mapping's `retry` block opts in to full jitter: each wait is then a random time between 1 s and the interval. The default is `false`, because the contract states the waits. The circuit cooldown and the circuit probe delays always use jitter: that is outage pacing, not the per-operation retry wait. A capped `Retry-After` from Primero can still raise a wait above the interval (next row). Each scheduled retry is audited as `retry_scheduled` (§8.9) |
| Budget | `retries_used` counts these failures. After the last interval → `failed`, alert, payload kept |
| Rate limiting | A 429 or 503 with `Retry-After` waits at least that long, capped at `PRIMERO_RETRY_AFTER_CAP_SECONDS` (default 900), and **consumes budget** like any retry, so a server that keeps saying 429 ends in `failed` |
| Uncertain outcomes | Never retried blindly. Reconciliation runs first (§8.7); if the check itself fails, it is repeated on the same retry schedule |
| Poison guard | An operation whose lease expired, or that crashed a worker, `PRIMERO_POISON_MAX_EXPIRIES` times (default 3, counted from the audit trail, no extra column) is parked as `needs_action: poison_operation` instead of looping. Counters are capped in code (`attempt_count`, `retries_used` stop at 30000) because the columns are small integers |
| Permanent errors | Not retried (`needs_action`) |

#### Layer 2: Circuit breaker for outages

The circuit is a gateway-wide state held in `primero_gateway_state`:

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: PRIMERO_CIRCUIT_THRESHOLD consecutive circuit signals (connect failure, timeout, 502-504)
    open --> half_open: probe succeeds (GET /api/v2/primero)
    open --> open: probe fails (next probe after a doubled, jittered delay, capped)
    half_open --> closed: the one test operation succeeds, or Primero gives any definite answer (even a 4xx)
    half_open --> open: the test operation hits a circuit signal
```

| State | Behaviour |
|---|---|
| **closed** | Normal operation; per-operation retries apply |
| **open** | Workers claim nothing. Operations stay `queued` or `retry_wait`; **no retries are consumed and nothing is marked failed**. `CircuitProbe` checks Primero after `PRIMERO_CIRCUIT_COOLDOWN_SECONDS`, doubling the delay up to `PRIMERO_CIRCUIT_PROBE_MAX_SECONDS` (default 60 s → 15 min), **with no time limit**. Intake continues normally: OPENCHS still receives 202 and the agent sees "Queued" |
| **half-open** | **Single flight:** one worker takes a token (valid for a lease plus grace, so a crashed tester cannot block it) and sends one real operation; every other worker claims nothing. Success, or any definite answer from Primero including a 4xx, closes the circuit (so a permanent error on the test operation cannot strand it half-open); a circuit signal re-opens it |

A success, or any definite non-transient answer, resets the consecutive-failure counter. **Only circuit signals count:** a 4xx never does, a plain 500 (usually one bad payload) never does, and a 429 does not. Timeouts and connection failures do, whether or not the operation class is a write. An authentication refusal opens the circuit with reason `auth` and holds probing for `PRIMERO_AUTH_PAUSE_SECONDS`, because Primero locks the account after 6 failed logins; nothing is consumed while paused.

### 10.5 Outage scenarios

| What is down | What happens | What prevents data loss | Recovery |
|---|---|---|---|
| **Primero** (or the network path to it) | Circuit opens; intake continues; operations wait | Every operation is committed to PostgreSQL before 202 is returned; the payload is kept encrypted until delivered | Probe succeeds → half-open → closed → backlog drains in order (§10.6) |
| **Primero is slow / partially failing** | Timeouts become uncertain outcomes and count toward the circuit, so a slow Primero opens it instead of leaving every operation `unresolved` forever | Reconciliation before any resend; deterministic case UUID | As above; reconciliation resolves the uncertain ones |
| **Primero authentication** (login refused, account locked) | At most one re-login where meaningful, then a pause of the lockout window; alert | Operations wait without consuming retries; no credential is sent while paused | Operator fixes the credentials or unlocks the account; the pause then ends on its own |
| **Gateway web process** | OPENCHS cannot submit (connection error or 5xx) | OPENCHS keeps the referral in its own outbox and resubmits with the **same** `Idempotency-Key` (§10.8); the gateway never returns 202 without a commit | Resubmission produces exactly one operation, even if the first attempt had actually been stored |
| **Gateway worker** | Operations accumulate as `queued`; `worker_down` alert | Queue is in the database | Worker restarts and claims the backlog; expired leases → `unresolved` → reconcile |
| **Gateway database** | API returns 503 (`not_ready`); the worker stops claiming and reconnects with back-off | Nothing is acknowledged that is not committed. If an HTTP call to Primero succeeded but recording the step failed, the step is repeated only after reconciliation (lease expiry → `unresolved`) | DB back → normal processing |
| **Gateway host restored from backup** | Operations accepted after the backup point are missing from the gateway | OPENCHS still holds its pending referrals and resubmits those whose status query returns 404. The deterministic UUID means a referral already created in Primero returns 409 and is reconciled, not duplicated | Resubmission, then "Verify deliveries since…" (§10.7) |
| **OPENCHS** (receiving status) | Callbacks fail | Callback outbox keeps the notifications; polling and `changed_since` always have the current status | Outbox delivers in order when OPENCHS returns; OPENCHS can catch up with `changed_since` |
| **Long outage (days)** | Circuit stays open; probes every 15 min at most | Payloads are never purged while undelivered | Escalating alerts (`circuit_open` at 15 min, 4 h and 24 h; `undelivered_aging` at 1, 3 and 7 days); delivery resumes automatically |

### 10.6 Recovery and backlog drain

When the circuit closes, `OutageRecovery` (`worker/recovery.py`) runs once, in one transaction, under the row lock of the open `primero_outage` record. Four workers closing the circuit at the same moment therefore recover once: the others find no open outage and do nothing.

1. Close the `primero_outage` record (`closed_at`, `failures_seen`, `operations_requeued`). The duration, the failures seen, the number of retry budgets reset and the number re-queued go in one `outage_recovered` audit event.
2. Set `retries_used = 0` for every operation in `retry_wait`, so each has its full budget again.
3. Re-queue operations that went to `failed` with error class `transient` while the outage was developing (`failed_at` between the first failure of the streak and the close time; the circuit state row keeps the time of the first failure as `streak_started_at`). They are due now with a full budget, in `seq` order. Each is audited as `requeued_after_outage`. Never re-queued: operations of a referral whose consent is withdrawn or declined, cancelled and `needs_action` operations, operations that failed for any other reason, and operations whose payload is no longer held. An operation that had an uncertain attempt at its current step is marked uncertain again, so the normal claim path reconciles it before anything is resent.
4. Open an informational `backlog_draining` alert with the count of operations waiting to be claimed (only when the drain rate is not 0). It is resolved when the drain finishes (§14.4).

The backlog is then delivered:

- **in order:** by `next_attempt_at`, then `seq`. Per-referral ordering still holds (a create always before its updates);
- **at a controlled rate:** at most `PRIMERO_DRAIN_RATE_PER_MINUTE` operations per minute across all workers, so a recovering Primero is not flooded. The limit is a token bucket in `primero_gateway_state` (row `drain`): one token, refilled continuously on the database clock, taken under a row lock, so the sends are evenly spaced (30 per minute is one every 2 s) and an idle hour never allows a burst. The drain starts when the circuit closes after an outage and ends when no operation is due; later work is sent at the normal rate. A worker that finds nothing to claim gives its token back. A rate of 0 turns the limit off;
- **emergencies first:** operations of an `emergency` referral are claimed before the rest and never wait for a token;
- **safely:** every operation that was `sending` when the outage hit is already `unresolved`, and goes through reconciliation before anything is resent (in `assisted` mode, after an operator resolves it, §8.7).

If the automatic re-queue was not enough (for example the outage outlived the retry budget of operations that failed for another reason), `primero_ops retry --status failed --reason primero_recovered [--since ISO] [--dry-run]` re-queues them in `seq` order with the same checks as Retry now.

**Display-ID backfill** (`services/display_ids.py`, `primero_backfill_display_ids [--batch N] [--dry-run]`). The `fetch_display_id` step never blocks delivery, so a referral can be delivered with an empty `primero_case_display_id`. The `scheduler` service (`primero_scheduler`) runs the backfill every `PRIMERO_DISPLAY_ID_BACKFILL_MINUTES` (default 5; 0 disables), claimed through a `primero_job_run` row so two schedulers never run it together. It selects referrals whose create operation is delivered and whose display ID is empty (oldest first, at most `PRIMERO_DISPLAY_ID_BACKFILL_BATCH` per run) and reads `GET /cases/{uuid}` with the field `case_id_display` only. The ID is stored with a conditional update, so a value set meanwhile (for example by an operator) is never overwritten. A case that is missing in Primero or has no ID yet is counted and left for the next run. Nothing is read while the circuit is not closed, and a run stops at the first Primero error, so a recovering Primero is not polled. No case content is handled; the run result (counts) is kept in `primero_job_run`.

**Case progress poll** (§8.12) follows the same rules: nothing is read while the circuit is not closed, and a run stops at the first Primero error.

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
| Referral cancelled by an operator before the case was created, or a corrected request after a validation error | Resubmit with the same `openchs_referral_id`: after a cancel use a **new** `Idempotency-Key` (the gateway reuses the referral and its case UUID, so there is never a second case); after a 422 nothing was stored, so any key works (§6.3) |
| Consent withdrawn or declined | Call `POST /referrals/{ref}/consent`; stop sending updates. Updates are refused (`consent_withdrawn`), queued ones are cancelled, delivered data is not recalled |
| Business status | Never show `Delivered` as `Accepted`: show `Accepted` only when `business_status` is `accepted`, which needs case progress to be on (§8.12). Otherwise it is `not_confirmed` |
| 404 on a status query for an accepted referral | Resubmit the original request (same key) and alert, because the gateway lost it (restore case, §10.5) |

---

## 11. Concurrency and consistency

### 11.1 Guarantees

| Hazard | Guarantee | Mechanism |
|---|---|---|
| Double-click / refresh / client retry | One operation | Unique (`client_id`, `idempotency_key`) + fingerprint |
| Two concurrent intake requests with the same key | One operation | `IntegrityError` → re-read and return the winner |
| Two workers, same operation | One sender | `FOR UPDATE SKIP LOCKED` claim + lease + guarded completion |
| Worker crash mid-call | No blind resend | Lease expiry (plus grace) → `unresolved` → reconcile |
| Worker stalls after sending, sweeper and a second worker act | No second referral | Lease renewed and ownership checked before every call (a stalled worker whose lease lapsed sends nothing); the sweeper waits for a grace period; the second worker reads the referral list before any POST |
| Referral POST lost or answered 5xx | One referral | Uncertain → read the referral list → resend only if ours is absent (Primero has no uniqueness check) |
| Operation keeps crashing or expiring | Parked, not looped | Poison guard → `needs_action: poison_operation` |
| Lost response on create | One case | Same UUID → 409 or GET check |
| Retried PATCH | No duplicate subform rows | Gateway lowercase-hex `unique_id` per row; the client refuses rows without one |
| Update overwriting a Ministry edit | Not overwritten | `complete_partial` reads current values and drops non-empty targets (§8.6) |
| Update overtaking its create | Ordered | Claim only when earlier same-referral operations are terminal |
| Two updates of one referral committing in a different order than their `seq` | Applied in `seq` order | `submit_update` locks the referral row before the operation is inserted, so `seq` follows commit order; the claim query lets an operation run only after every earlier one of the referral is terminal (§11.3) |
| Consent withdrawn while a worker is mid-delivery | No send starts after the withdrawal is recorded, except the one request already on the wire | The worker re-checks consent right before every write call and before every step; the withdrawal locks the referral, cancels queued work and never touches a `sending` operation (§11.5) |
| Two referrals for one OPENCHS case | One referral | Advisory lock on (client, case id) plus a live-referral check in the intake transaction (§6.3) |
| Payload swapped between rows | Never sent | The ciphertext carries the operation id and case UUID, checked after decrypting (§13.2) |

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
    attempt_count = LEAST(o.attempt_count + 1, 30000), updated_at = now()
FROM due WHERE o.id = due.id
RETURNING o.*;
```

The worker claims **one operation at a time** (`:batch` = 1 per claim, repeated up to `PRIMERO_WORKER_BATCH` times per tick), so the lease starts when that operation's own processing starts and a slow batch can never expire operations that have not begun.

- **Lease length:** `PRIMERO_LEASE_SECONDS` (default 300), per operation. It is renewed (heartbeat) before every Primero call; a single call is bounded by the connect plus read timeout (35 s), so the call-boundary renewal keeps the lease alive for as long as the operation makes progress.
- **Ownership check before each call:** `UPDATE … SET lease_until = now() + lease WHERE id = :id AND lease_owner = :worker AND status = 'sending' AND lease_until > now()`. Zero rows: stop before sending.
- **Completion:** `UPDATE … WHERE id = :id AND lease_owner = :worker AND status = 'sending'`.
- **Sweeper:** acts only when `lease_until < now() - PRIMERO_LEASE_GRACE_SECONDS` (default 60; keep it above the longest call). With the renewal above, the sweeper cannot act while a call is in flight.

**Lease timing and the residual double-send risk.** `renew_lease(require_live=True)` runs before every Primero call and the request follows. A worker that stalls between the two for longer than the lease could still send after the sweeper and a second worker have acted, and Primero has no uniqueness check on referrals. Three bounds keep that window closed:

- the system check `primero.E010` is an Error in every environment when `PRIMERO_LEASE_SECONDS` is below 4 times (`PRIMERO_CONNECT_TIMEOUT` + `PRIMERO_READ_TIMEOUT`) (140 s at the defaults 5 and 30), and `primero.E011` when `PRIMERO_LEASE_GRACE_SECONDS` is below that sum, so the lease always outlasts several calls and the sweeper never acts while a call is in flight;
- the executor refuses to send, right after renewing, when the lease left on the database clock is shorter than one call (connect plus read timeout); the operation stays leased for the sweeper and nothing is sent;
- the second worker never POSTs a referral without first reading the referral list (§8.5), and an uncertain outcome is reconciled before any resend.

What remains: a process freeze (paused container, swap storm, stop-the-world) of more than `PRIMERO_LEASE_SECONDS` plus `PRIMERO_LEASE_GRACE_SECONDS` that begins after the lease check and ends after the sweeper and a second worker have read the referral list but before the first worker's request leaves the machine. Its length must exceed the lease plus grace (360 s at the defaults) and it must fall in the few microseconds between the check and the socket write. This is accepted; the cost, if it happens, is one duplicate referral on one case, which the post-incident verification (§10.7) finds. Do not shorten the lease or the grace below the check's limits.

### 11.3 Ordering rule

An operation that follows a `failed` or `needs_action` operation of the same referral stays blocked until that earlier operation is resolved or cancelled. An update to a case that was never created must not be attempted. The admin shows these as "blocked by earlier operation".

Update `seq` is allocated at insert. `submit_update` locks the referral row (`SELECT ... FOR UPDATE`) in the same transaction as the insert, so two concurrent updates for one referral are numbered in the order they commit, and the claim query then runs them in that order. The same lock makes the consent re-check inside the transaction see a decision that committed meanwhile.

### 11.4 Clocks

All due times, leases and ordering use the database clock (`now()`), never worker clocks.

### 11.5 Consent withdrawal against delivery

`record_consent` locks the referral, stores the decision and cancels what has not started: queued, waiting and held updates, and a create that has made no Primero call. It never touches a `sending` operation. A worker checks consent (`_stop_if_consent_withdrawn`) at the start of every step and again immediately before each write call (create, refer, patch), so the gap between the last check and the request is the lease renewal only. Whatever the interleaving, the outcome is one of:

- withdrawal before the check: the operation is cancelled and nothing is sent;
- withdrawal after the check: the request already on the wire completes and cannot be recalled (delivered data is never recalled); the next step sees the withdrawal, so a create stops before `refer` and is held as `needs_action: consent_withdrawn` for an operator, and queued updates behind an in-flight update are cancelled;
- nothing further is sent for the referral.

---

## 12. Configuration specification

### 12.1 Tiers

| Tier | Content | Storage | Change process |
|---|---|---|---|
| 1. Secrets | Primero integration password, payload encryption keys, per-client callback signing secrets (encrypted in the database), alert webhook secret, DB password, Django secret key | Secret store, Docker or Kubernetes secrets (files read through `NAME_FILE`) or a root-only environment file on the host, per environment (§12.5, [ENVIRONMENTS.md](ENVIRONMENTS.md)) | Operations procedure (rotation, §12.5 and §16.5). Never in Git, admin, logs or API responses |
| 2. Deployment settings | URLs, timeouts, worker sizing, retention, alert recipients, feature switches | Environment variables | Deployment change; visible read-only on the status page |
| 3. Business configuration | Field rules, code tables, services and recipients, profiles, update types, retry intervals, deny-lists | `primero/config/lesotho.mapping.yaml` in Git | Pull request with review (code-table rows also need their approval recorded in the file), then redeploy. No code change |

### 12.2 Environment variables

| Variable | Tier | Default | Required | Meaning |
|---|---|---|---|---|
| `PRIMERO_BASE_URL` | 2 | n/a | yes | e.g. `https://<lesotho-instance>/api/v2` |
| `PRIMERO_USERNAME` | 2 | n/a | yes | Integration account |
| `PRIMERO_PASSWORD` | **1** | n/a | yes | `NAME_FILE` accepted (§12.5) |
| `PRIMERO_CA_BUNDLE` | 2 | system | no | Custom CA path |
| `PRIMERO_CONNECT_TIMEOUT` / `PRIMERO_READ_TIMEOUT` | 2 | 5 / 30 s | no | One call lasts at most their sum. The lease and the sweeper grace are checked against it at start-up (§11.2) |
| `PRIMERO_AUTH_MODE` | 2 | `basic` | no | `basic`, `session` or `idp` (§7.1) |
| `PRIMERO_AUTH_PAUSE_SECONDS` | 2 | 1800 | no | Pause after a refused login (Primero locks the account for 30 min after 6 failures) |
| `PRIMERO_CREDENTIAL_REFRESH_SECONDS` | 2 | 300 | no | How often a running worker re-reads the Primero credentials from their source, so a rotated `NAME_FILE` takes effect without a restart (§7.1, §12.5). A 401 also triggers a re-read |
| `PRIMERO_BEARER_TOKEN` | 2 | empty | yes | `idp` mode: a static Bearer token |
| `PRIMERO_IDP_TOKEN_URL`, `_CLIENT_ID`, `_SCOPE` | 2 | empty | no | `idp` mode: client-credentials token endpoint of the identity provider |
| `PRIMERO_IDP_CLIENT_SECRET` | 2 | empty | yes | `idp` mode |
| `PRIMERO_LEASE_GRACE_SECONDS` | 2 | 60 | no | The sweeper acts only this long after a lease expires (at least the connect plus read timeout, or the start-up check fails: `primero.E011`, §11.2) |
| `PRIMERO_POISON_MAX_EXPIRIES` | 2 | 3 | no | Lease expiries or crashes before an operation is parked as `poison_operation` |
| `PRIMERO_RETRY_AFTER_CAP_SECONDS` | 2 | 900 | no | Upper bound on a server-supplied `Retry-After` |
| `PRIMERO_MAPPING_FILE` | 2 | `primero/config/lesotho.mapping.yaml` | no | The file `primero_mapping activate` reads; changing it does nothing by itself (§8.3) |
| `PRIMERO_ENVIRONMENT` | 2 | `production` (`development` when `DEBUG` is on) | no | `production` enables the startup checks (§13.1) and the two-person activation gate (§8.3) |
| `PRIMERO_MAPPING_AUTO_ACTIVATE` | 2 | on outside production, off in production | no | Activate the configured file when nothing is active (development and tests) |
| `PRIMERO_PAYLOAD_KEYS` | **1** | n/a | yes | Comma-separated `id:fernet_key`; the first is used for encryption |
| `PRIMERO_WORKER_BATCH` | 2 | 5 | no | |
| `PRIMERO_WORKER_POLL_SECONDS` | 2 | 2 | no | |
| `PRIMERO_LEASE_SECONDS` | 2 | 300 | no | At least 4 times the connect plus read timeout, or the start-up check fails (`primero.E010`, §11.2) |
| `PRIMERO_CIRCUIT_THRESHOLD` / `PRIMERO_CIRCUIT_COOLDOWN_SECONDS` | 2 | 5 / 60 | no | Consecutive transient failures that open the circuit; delay before the first probe |
| `PRIMERO_CIRCUIT_PROBE_MAX_SECONDS` | 2 | 900 | no | Longest gap between probes during a long outage |
| `PRIMERO_DRAIN_RATE_PER_MINUTE` | 2 | 30 | no | Maximum operations sent per minute while a backlog drains after an outage (§10.6); emergencies are exempt; 0 turns the limit off |
| `PRIMERO_UUID_NAMESPACE` | 2 | n/a | yes | Fixed UUID namespace per environment for deterministic case UUIDs; never changed once in use |
| `PRIMERO_UNDELIVERED_ALERT_DAYS` | 2 | 1, 3, 7 | no | Escalating alert thresholds for undelivered work |
| `PRIMERO_RECONCILE_MODE` | 2 | `automatic` | no | `automatic`: the worker reads Primero to reconcile uncertain steps. `assisted`: the worker never claims `unresolved` operations; operators resolve them (§8.7). Any other value stops start-up |
| `PRIMERO_DRIFT_CHECK_MINUTES` | 2 | 60 | no | Minutes between drift checks by the worker (§8.4.5); 0 disables the scheduled check |
| `PRIMERO_RETENTION_DAYS` | 2 | 730 | no | `primero_purge` removes terminal operations and audit events older than this (§5.3) |
| `PRIMERO_UNDELIVERED_PAYLOAD_DAYS` | 2 | 0 (never) | no | Opt-in: `primero_purge` drops the held payload of work still undelivered after this many days and marks it `failed` (audited) |
| `PRIMERO_AUTH_FAIL_ALERT_THRESHOLD` / `PRIMERO_AUTH_FAIL_WINDOW_MINUTES` | 2 | 10 / 10 | no | Failed authentications within the window that open the `auth_failures` alert |
| `PRIMERO_HEALTH_DETAIL_NETWORKS` | 2 | `127.0.0.1/32,::1/128` | no | Networks that see the `/health` detail without a client key |
| `ADMIN_SESSION_MINUTES` | 2 | 30 | no | Admin idle timeout |
| `DB_MIGRATE_USER` / `DB_MIGRATE_PASSWORD` (**1**) | 2 | empty | no | Schema-owner role used only by `entrypoint.sh` for migrations; the services run as `DB_USER` (§13.3). `DB_MIGRATE_PASSWORD_FILE` is supported for the migration step |
| `GATEWAY_BIND` / `GATEWAY_PORT` | 2 | `127.0.0.1` / 8000 | no | Compose published address and port (loopback by default) |
| `PRIMERO_ALERT_EMAILS` | 2 | empty | yes in prod | Comma-separated; empty: e-mail notifications off |
| `PRIMERO_ALERT_WEBHOOK_URL` | 1 | empty | no | Webhook that receives alerts as JSON; empty: off |
| `PRIMERO_ALERT_WEBHOOK_SECRET` | **1** | empty | with webhook | Signs the alert webhook body: header `X-Gateway-Signature: t=<unix>,v1=<HMAC-SHA256(secret, t + "." + body)>` (the status callback of §6.4 uses the Standard Webhooks headers and a per-client secret instead). Shown only as set / not set |
| `PRIMERO_ALERT_WEBHOOK_TIMEOUT` | 2 | 5 s | no | Webhook timeout; TLS verification is always on |
| `PRIMERO_ALERT_ENVIRONMENT` / `PRIMERO_ALERT_ADMIN_URL` | 2 | `gateway` / empty | no | Environment name and public base URL used for the admin link in notifications |
| `PRIMERO_ALERT_NOTIFY_RESOLVED` | 2 | on | no | Send a "Resolved" message on the same channels when an alert that was notified clears (§14.4) |
| `PRIMERO_WATCHDOG_HEALTH_URL` | 2 | empty | for the watchdog | Health URL that `primero_watchdog` calls (§14.5) |
| `PRIMERO_WATCHDOG_TIMEOUT` | 2 | 10 s | no | Watchdog request timeout |
| `PRIMERO_WATCHDOG_KEY_ENV` | 2 | empty | no | Name of an environment variable that holds an OPENCHS client key, so an outside watchdog sees the worker detail of `/health`. Only the name is a setting; the value is never stored |
| `PRIMERO_ALERT_EVAL_SECONDS` / `PRIMERO_ALERT_RENOTIFY_MINUTES` | 2 | 60 s / 60 | no | Evaluator interval (0 disables it) and re-notify interval for an open alert |
| `PRIMERO_UNRESOLVED_STUCK_MINUTES` / `PRIMERO_NEEDS_ACTION_BACKLOG_HOURS` / `PRIMERO_QUEUE_STALLED_MINUTES` | 2 | 30 / 4 / 10 | no | Thresholds of the §14.4 rules of the same names |
| `PRIMERO_CIRCUIT_ALERT_MINUTES` / `PRIMERO_CIRCUIT_ESCALATE_HOURS` | 2 | 15 / 4,24 | no | Circuit open this long before the first notice; later escalations |
| `PRIMERO_CALLBACK_BACKLOG_MINUTES` | 2 | 60 | no | Age of the oldest pending callback that raises `callback_backlog` |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` (**1**), `DEFAULT_FROM_EMAIL` | 2 | localhost / 25 / off | for e-mail | Django SMTP settings used for alert e-mail |
| `PRIMERO_CALLBACK_ALLOW_HTTP` | 2 | on outside production, off in production | no | Allow a plain `http` callback URL (§6.4) |
| `PRIMERO_CALLBACK_ALLOWED_NETWORKS` | 2 | empty | no | Comma-separated CIDRs a callback URL may resolve into although they are private (for example an internal OPENCHS subnet). Empty: only global addresses |
| `PRIMERO_CALLBACK_CONNECT_TIMEOUT` / `PRIMERO_CALLBACK_READ_TIMEOUT` | 2 | 3 / 5 s | no | Callback timeouts |
| `PRIMERO_CALLBACK_MAX_RESPONSE_BYTES` | 2 | 65536 | no | Most of a callback response that is read before it is discarded |
| `PRIMERO_CALLBACK_BACKOFF_BASE_SECONDS` / `PRIMERO_CALLBACK_BACKOFF_CAP_SECONDS` | 2 | 30 / 3600 | no | Retry delay is random in [1, min(cap, base * 2^(attempt-1))] seconds |
| `PRIMERO_CALLBACK_MAX_ATTEMPTS` / `PRIMERO_CALLBACK_WINDOW_HOURS` | 2 | 30 / 72 | no | A callback is given up after this many attempts or hours, and `callback_failed` opens |
| `PRIMERO_CALLBACK_POLL_SECONDS` / `PRIMERO_CALLBACK_BATCH` | 2 | 5 / 20 | no | Sender loop interval and rows sent per cycle |
| `PRIMERO_STATUS_THROTTLE` | 2 | `300/min` | no | Per client, for the feed and the operation and referral lookups; separate from `PRIMERO_API_THROTTLE` |
| `PRIMERO_API_THROTTLE` | 2 | `60/min` | no | Per client |
| `REDIS_URL` | 2 (1 if it carries a password) | empty | yes in prod | Shared cache for the rate-limit counters. Empty: per-process counters (single-process development only) |
| `PRIMERO_MOCK_ENABLED` | 2 | false | no | Dev/test only; refused when `DEBUG=False` |
| `PRIMERO_TRUSTED_PROXY_IPS` | 2 | empty | no | Reverse proxies whose `X-Real-IP` is trusted for the client IP allow-list |
| `PRIMERO_HEARTBEAT_STALE_SECONDS` | 2 | 120 | no | Worker heartbeat age after which health reports the worker as stale |
| `LOG_FORMAT` | 2 | `json` (`text` when `DEBUG` is on) | no | `json`: one JSON object per line; `text`: readable lines. Both redact (§14.1). Any other value stops start-up |
| `LOG_LEVEL` | 2 | `INFO` | no | Root log level |
| `PRIMERO_METRICS_TOKEN` | **1** | empty | no | Bearer token for `GET /metrics`; empty switches the endpoint off (404) (§14.2) |
| `PRIMERO_DISPLAY_ID_BACKFILL_MINUTES` / `PRIMERO_DISPLAY_ID_BACKFILL_BATCH` | 2 | 5 / 50 | no | Interval of the display-ID backfill run by the scheduler (0 disables) and the most referrals read per run (§10.6) |
| `PRIMERO_PROGRESS_ENABLED` | 2 | `False` | no | Reads the referral and case status of delivered referrals from Primero (§8.12). Off by default; switched on per environment |
| `PRIMERO_PROGRESS_MINUTES` / `PRIMERO_PROGRESS_BATCH` / `PRIMERO_PROGRESS_STOP_DAYS` | 2 | 60 / 50 / 365 | no | Interval of the progress poll run by the scheduler (0 disables), the most referrals read per run, and the days after delivery beyond which a referral is no longer read (§8.12) |
| `PRIMERO_ADMIN_LOCKOUT_FAILURES` / `PRIMERO_ADMIN_LOCKOUT_MINUTES` | 2 | 5 / 15 | no | Failed admin logins per user name inside the window before that user name is refused until the window ends; 0 disables (§13.1) |
| `DB_STATEMENT_TIMEOUT_MS` / `DB_LOCK_TIMEOUT_MS` / `DB_IDLE_IN_TX_TIMEOUT_MS` | 2 | 30000 / 5000 / 60000 | no | PostgreSQL limits set on every session through the connection options (0 = none). `entrypoint.sh` raises them for the migration step and the `maintenance` service for the purge (§16.6) |
| `MAINT_DB_USER` / `MAINT_DB_PASSWORD` (**1**) | 2 | `DB_USER` / `DB_PASSWORD` | in prod | Credentials the `maintenance` service gives to `primero_purge` (the `gateway_maint` role, §13.3). With `docker-compose.prod.yml` the password is the Docker secret `gateway_maint_db_password`, given to the service as `DB_PASSWORD_FILE` |
| `PURGE_HOUR_UTC` | 2 | 2 | no | Hour (UTC) of the daily purge run by the `maintenance` service |
| `NGINX_HTTP_BIND` / `NGINX_HTTPS_BIND` / `TLS_DIR` | 2 | `0.0.0.0` / `0.0.0.0` / `./deploy/nginx/tls` | no | `docker-compose.prod.yml`: published addresses of nginx and the directory with `fullchain.pem` and `privkey.pem` |
| `BACKUP_DIR`, `BACKUP_AGE_RECIPIENT` or `BACKUP_GPG_RECIPIENT`, `BACKUP_RETENTION_DAYS`, `BACKUP_POST_HOOK`, `COMPOSE_DB_SERVICE`, `COMPOSE_FILES` | 2 | `./backups`, none, 14, none, none, none | recipient: yes | Read by `deploy/backup.sh` and `deploy/restore.sh` from their own environment, not by the gateway (§16.6). `RESTORE_AGE_IDENTITY`, `LIVE_DB`, `RESTORE_CONFIRM_LIVE` are the restore-side counterparts |

Settings are read once into a frozen `PrimeroSettings` dataclass (`primero/settings.py`). Invalid or missing required values make `primero_check` fail and put the API into the 503 `not_ready` state.

`primero_refset upload --source NAME --name SET --file FILE` imports UTF-8 CSV or JSON. Each row has `code`, `label` and `parent_code`. The admin also supports upload and a read-only tree. `primero_refset list` shows versions. `fetch` replaces `--file` with `--root CODE` and traverses the OPENCHS categories endpoint for category and location vocabularies. The configured source UUID, HTTPS API base and read-only bearer credential come from `OPENCHS_REFSET_SOURCE_ID`, `OPENCHS_REFSET_BASE_URL` and `OPENCHS_REFSET_TOKEN`.

To edit a mapping, create a draft from the active snapshot, read destination options, attach synthetic envelopes, and save the field and value rules. Preview both create and update, review the diff, and submit. A staff approver reviews and activates the draft or returns it with feedback. Export downloads the active YAML. Legacy CSV references resolve against the draft's base snapshot, so they need the corresponding CSV files if used outside the workbench.

See the [gateway integrations runbook](GATEWAY_INTEGRATIONS_RUNBOOK.md) for deployment, staging acceptance and rollback.

The destination host list is `GATEWAY_DESTINATION_ALLOWED_HOSTS`. `GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS` lists comma-separated `host=ENV_NAME` pairs for authenticated configured destinations and scheduled source reference imports. It defaults to empty. Provision bindings for existing configured connections before upgrade. Secrets remain in their process environment, with only the variable names in proposals and connection rows. A private address requires an explicitly approved network in `GATEWAY_DESTINATION_ALLOWED_NETWORKS`. Staff with the connection role can submit a change in Django admin. A separate approver can activate it in production. An approved route records the data-sharing reference and the permitted operation types. Changes to connection settings wait for undelivered operations to settle. An existing destination with referrals keeps its connector type and base URL. A new endpoint uses a new destination and route.

To configure a connection, set the approved hostname and credential variables on the host. In Django admin, open Connection proposals and add a destination proposal with its code, name, connector type, environment, enabled flag and connection settings. For REST supply `base_url` and `create_path` and, when available, `reconcile_path` and `update_path`. For Primero supply `base_url`, auth mode and the credential variable names. Approve the proposal, then propose the source, route code, destination, permitted operation types and data-sharing reference. The approval screen records who authorised each change. Create a new routed source with `primero_client_key create NAME --source-routing --display-name "Display name"`. Keep the existing credential for default Primero traffic. Activate a mapping in the Mapping workbench by choosing the route before creating a draft. The equivalent CLI uses `primero_mapping activate --route ID --file PATH`, with `history --route ID` and `rollback --route ID` for inspection and recovery. Each route has its own active pointer and approval history. Accepted operations retain their mapping snapshot, including across worker retries. Explicit-route status feeds and callbacks carry the `destination` code and legacy responses keep their original shape. Use the mock fixtures for delivery and reconciliation verification.

REST connections support `none`, `basic`, `bearer`, `api_key`, `oauth` and `hmac`. The header and optional prefix for API keys use `api_key_header` and `api_key_prefix`. OAuth uses `token_url`, `username_env` and `secret_env`, optional `oauth_scope` and `oauth_audience`, and `oauth_client_auth` of `client_secret_basic` (default) or `client_secret_post`. Tokens are cached and refreshed before expiry. A resource 401 causes at most one fresh token and retry with the same body and idempotency key. HMAC uses `hmac_header`, `hmac_algorithm`, `hmac_template` and optional `hmac_timestamp_header`. The default remains `X-Gateway-Signature` with `t=<unix>,v1=<hex HMAC-SHA256(timestamp.body)>`. The `body` template sends the hex digest alone. Header names cannot take the place of reserved or idempotency headers.

Configured REST and Primero use `client_cert_env` and `client_key_env` for optional mTLS. Both names are host-bound and their values point to existing absolute local files. The environment-configured Primero can use `PRIMERO_CLIENT_CERT_ENV` and `PRIMERO_CLIENT_KEY_ENV`. The token endpoint does not receive the resource server's client certificate.

To schedule a reference-list refresh, approve the HTTPS host and set a read-only credential in the scheduler environment. A reference connection proposal accepts bearer (default), Basic, API key and OAuth using the REST names above. Configure `primero_refset configure --source NAME --name SET --root ID --base-url URL --secret-env ENV_NAME --refresh-minutes 1440`. The scheduler stores immutable versions and tracks the most recently observed version for that source. A removed code covered by a pinned mapping opens a reference drift alert. Refresh leaves mapping activation under operator approval. Use `primero_refset disable --source NAME --name SET` to stop a connection.

Approved reference proposals default to `reference_format: openchs`. A `json_tree` proposal defines a
same-origin `fetch_config.path` and optionally `children_path` with `{parent}` and `{root}`. The format
accepts a flat list or a tree. `items`, `code`, `label` and `parent` are dotted selectors and may
include array indexes. A bounded `next_link` or `page_parameter` can page through the vocabulary.
Next links remain on the same HTTPS origin and path. Both formats share host-bound authentication,
redirect refusal, response size and row limits and immutable versions. Failed authentication or
invalid vocabulary snapshots raise an alert without replacing a version or affecting other sources.

### 12.3 Mapping file schema (summary)

| Key | Content |
|---|---|
| `version` | Semantic version string |
| `approval` | `{ministry_reference, approved_on, approved_by}`; must be complete for a production activation (§8.3) |
| `module_id` | `primeromodule-cp` |
| `profiles` | `standard` and `emergency`, optionally `partial` (the minimum for a partial referral; the Ministry confirms it): lists of gateway-required targets |
| `reporter_targets` | Targets that carry reporter details; every rule writing one needs `when: not referral.reporter_anonymous` |
| `case_rules` | List of rules (§8.4.1) |
| `lookups` | Named code tables. Each is either an inline dict `{source_id: {primero_id, expected_label, approved}}` or a path to a CSV file relative to the mapping file. CSV header: `openchs_code,openchs_label,primero_id,expected_label,approved` (`openchs_label` is for humans; `approved` accepts yes/no/true/false/1/0, any case; UTF-8, Excel-saved files are fine). A row with a blank `primero_id` is a known code that is still unmapped: it is kept in the sheet but left out of the loaded table, so a referral carrying it is held |
| `services` | `{code: {label, service_type, transitioned_to, active}}` |
| `referral` | Notes template (non-sensitive) |
| `consent` | Target fields for consent for services, disclosure and lawful basis. The consent rules themselves (§8.4.3) are fixed in code |
| `reference_target` | Primero field that carries the OPENCHS case ID; reconciliation uses it to recognise our case |
| `update_types` | Enable flags and rules per type |
| `protected_targets` | Fields updates may never write |
| `never_send` | Deny-list paths |
| `retry` | `intervals_minutes: [1, 5, 30, 120]` (the waits before each of the four retries) and `jitter` (boolean, optional, default `false`: exact waits; `true` makes each wait random up to its interval, §10.4). Operations-owned tuning, outside the Ministry-approved content |
| `flags` | Feature switches, e.g. `supporting_material_indicator: false`; the indicator is never sent (§8.4.8) |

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
| Connection | Test connection reads Primero forms, a REST health resource or the reference tree root through the approved authentication. Admin reports an outcome and shows credential variable names with set or not set status. |
| Drift | Last drift check time and result |
| Worker | Heartbeats, versions, last claim time |
| Queue | Counts by status, oldest due item, open alerts, and the headline counts below |

Headline counts (metadata only):

| Count | Meaning |
|---|---|
| Queue size | Operations still to be delivered: `queued`, `retry_wait` and `sending` |
| Failed | Operations in `failed` |
| Retries exhausted | Failed operations that used the mapping's whole retry budget |
| Needs attention | `needs_action` plus `unresolved` |
| Reconciliation backlog | `unresolved` operations, how many have been stuck longer than `PRIMERO_UNRESOLVED_STUCK_MINUTES`, and the age of the oldest |
| Referrals with an unconfirmed case link | Referrals whose linkage is `unresolved`, or whose case exists but whose display ID has not been read back |

In the Settings panel a secret variable shows `set`, `not set` or `invalid` (both `NAME` and `NAME_FILE` set, or an unreadable file).

A second read-only page, `/admin/primero/mapping/`, shows the active mapping in detail (lookup tables, approval, services, live label status from the last drift result; §8.10). Both pages are linked from the admin index, and the status page links to the mapping page.

### 12.5 Secrets from files, and rotation

Every secret can be given as `NAME` (the value) or `NAME_FILE` (the path of a file that holds it), so Docker secrets, Kubernetes secrets and files written by a vault agent work unchanged (`gateway/secret_store.py`).

- Setting both `NAME` and `NAME_FILE` is an error, never a silent preference. An empty value counts as unset. One trailing newline is removed from a file; nothing else is trimmed. A file is at most 64 KiB and must be UTF-8.
- Secrets that accept `_FILE`: `SECRET_KEY`, `DB_PASSWORD`, `PRIMERO_USERNAME`, `PRIMERO_PASSWORD`, `PRIMERO_BEARER_TOKEN`, `PRIMERO_IDP_CLIENT_SECRET`, `PRIMERO_PAYLOAD_KEYS`, `PRIMERO_UUID_NAMESPACE`, `PRIMERO_ALERT_WEBHOOK_SECRET`, `PRIMERO_METRICS_TOKEN`, `EMAIL_HOST_PASSWORD`, `OPENCHS_REFSET_TOKEN`, and any outbound credential or certificate-path variable named in a destination.
- The start-up check `primero.E015` stops the gateway when a secret has two sources or its file cannot be read. The admin status page shows such a variable as `invalid`.
- **Rotation without a restart** works for the Primero credentials (§7.1) and for outbound credentials named by a destination (read on every request). Write the new value to a new file, `mv` it over the old one (atomic), and the running worker uses it within `PRIMERO_CREDENTIAL_REFRESH_SECONDS` or at the next 401. Then revoke the old credential in Primero or the identity provider.
- **Emergency revocation:** empty or remove the file. Sending with the old value stops within the refresh interval, or at the next 401 (outbound credentials: at once).
- **Restart needed:** `SECRET_KEY`, `DB_PASSWORD`, the payload keys, the UUID namespace and the alert, metrics and e-mail secrets are read at start. A plain environment variable of a running process cannot be rotated. There is no built-in vault client: a vault agent or the orchestrator writes the files.
- `docker-compose.prod.yml` mounts one Docker secret per file under `/run/secrets/` and blanks the plain variable (§16.1). `entrypoint.sh` accepts `DB_MIGRATE_PASSWORD_FILE` for the migration step.

---

## 13. Security design

### 13.1 Threats and mitigations

| Threat | Mitigation |
|---|---|
| Someone other than OPENCHS calls the API | Hashed client keys, IP allow-list (nginx + per key), TLS, throttling |
| Key leakage | Keys shown once at creation; hashed at rest; rotation and revocation command; `last_used_at` monitoring |
| Replay / duplicate submissions | Idempotency keys + fingerprint |
| Interception on configured outbound connections | TLS 1.2 or newer, verified server certificates, checked addresses, redirects disabled and optional client certificates on Primero and REST resource requests |
| Secret handling | Secrets are held per environment in a secret store or Docker or Kubernetes secrets, rotatable and revocable (§12.5). Values never appear in logs, exceptions, `repr` or the admin, which shows `set`, `not set` or `invalid`. Rotation without a restart works for the file form of Primero and outbound credentials |
| Credential exposure | Proposals store host-bound variable names. OAuth responses and credentials are used in process memory. Admin reports name and presence only. Missing enabled-connection names are reported at startup. |
| Gateway account misuse in Primero | Dedicated least-privilege role: create, write approved forms, refer, read own records; no search, export, approval or admin |
| Data exposure at rest | Only the mapped payload is stored, Fernet-encrypted, deleted on completion; encrypted backups |
| Data exposure in logs / errors | Redacting filter and formatter on the root, Django and gunicorn loggers (`gunicorn.conf.py`); exceptions are logged as class name and stack frames only (no message, no locals); no body logging; Primero error `message` dropped; API errors carry field paths, not values |
| Tampering with history | Hash-chained audit; DB role without UPDATE/DELETE on audit |
| Operator abuse | Group-restricted admin behind nginx protection; no payload viewer; every view and action audited. The audit trail is visible only to the operators and viewers groups (or superusers), each opening is recorded as `audit_viewed`, and events cannot be added, changed or deleted through the admin |
| Guessing an operator password | `primero/admin_lockout.py`: after `PRIMERO_ADMIN_LOCKOUT_FAILURES` (5) failed logins for one user name inside `PRIMERO_ADMIN_LOCKOUT_MINUTES` (15), that user name is refused until the window ends, even with the right password; a per-address counter with three times the limit stops one source cycling through user names. Counters are in the shared cache, a successful login clears the user's counter, a cache outage never locks anyone out. Built in instead of django-axes: no dependency or tables, and the failure is already audited (`admin_login_failed`, reason `bad_credentials` or `locked_out`) and alerted. A second factor is not built in: the admin lives behind the operator network allow-list in nginx (§16.2), and where a second factor is required it is enforced in front of nginx (VPN, an identity-aware proxy or client certificates) rather than by a TOTP library inside Django, which would add device tables and an enrolment flow for a handful of operators |
| Case content flowing back from Primero | The progress poller (§8.12) reads two status values and stores nothing else: no notes, no rejection reasons, no case fields. Off by default; audit data allows only `referral_status` and `case_status` |
| Wrong data on a child's case | Reviewed code tables with expected labels; drift check; no guessing; deny-lists; protected targets |
| Misconfiguration in production | `manage.py check` (run by `entrypoint.sh`) refuses to start when `DEBUG` or the mock is on, the Primero or webhook URL is not `https://`, `ALLOWED_HOSTS` is empty or has a wildcard, a secret is missing or a placeholder (the Primero user name and password in `basic` and `session` mode; a bearer token or the IdP client settings in `idp` mode; an unknown `PRIMERO_AUTH_MODE` is refused), cookies are not Secure, HSTS is off or mapping auto-activation is on; a `PRIMERO_PAYLOAD_KEYS` value that does not parse fails `primero.E012` in every environment; two-person mapping activation (§8.3) |
| Unreviewed mapping change goes live | Validate-then-activate with immutable snapshots, rollback and history (§8.3) |
| Credential guessing, incident detection (DSR-10) | Failed client authentications are counted (in the shared cache; in the process while the cache is down, so the limits fail closed) and an alert opens above `PRIMERO_AUTH_FAIL_ALERT_THRESHOLD`. The audit trail gets a bounded number of rows (`auth_failed`, key-id prefix only): per source and window one row at the 1st, 10th, 100th ... failure with the running count, and at most 6 rows per event type and window, so an unauthenticated caller cannot grow the chain or its lock queue. A source address with more than 30 failures in a minute gets 429 and nothing more is written; a valid key is never blocked. The same for admin logins |
| Information leak through `/health` | Unauthenticated callers outside `PRIMERO_HEALTH_DETAIL_NETWORKS` get only `{status}`; the detail needs a client key. Readiness includes a fresh worker heartbeat; `?probe=live` (database only) is for the container healthcheck |
| Server-side request forgery through the callback URL | https only in production, every resolved address must be global unless allow-listed, the connection goes to the checked address (no rebinding), no redirects, no proxies, short timeouts, a response-size cap (§6.4) |
| Dependency vulnerabilities | Runtime dependencies pinned in `requirements/base.txt` |

### 13.2 Cryptography

| Use | Algorithm | Key handling |
|---|---|---|
| Payload at rest | Fernet (AES-128-CBC + HMAC-SHA256) via `MultiFernet` | `PRIMERO_PAYLOAD_KEYS`; rotation adds a new first key; `primero_rotate_keys` re-encrypts pending payloads; old keys are removed once none reference them |
| Payload binding | The bundle carries `_bind` (operation id, case UUID) inside the ciphertext | Checked after decrypting and before any call; a mismatch is `needs_action: payload_unreadable` (detail `binding`). Bundles written before the binding existed are accepted unchanged; `primero_rotate_keys` and Re-validate keep it |
| Client keys | SHA-256 of 256-bit random secret, constant-time compare | Generated by `primero_client_key create`; shown once |
| Callback signature | Standard Webhooks: HMAC-SHA256 over `id.timestamp.body`, base64 | Per-client `whsec_` secret, encrypted with the payload key (`primero_callback_config reencrypt` after a rotation) |
| Audit chain | SHA-256 | n/a |

### 13.3 Database roles

| Role | Grants |
|---|---|
| `gateway_app` | DML on `primero_*` tables **except** UPDATE/DELETE on `primero_audit_event`; not a superuser, owns nothing |
| `gateway_migrate` | DDL and schema ownership (used only by migrations at deploy) |
| `gateway_maint` | SELECT and DELETE on audit (purge job only, run as a separate command with this role) |

`deploy/db_roles.sql` also sets session limits per role as a backstop (`gateway_app`: statement 30 s, lock 5 s, idle in transaction 60 s; `gateway_maint`: 30 min, 30 s, 5 min; `gateway_migrate`: no statement limit, lock 60 s, idle 10 min). The gateway sets its own through the connection options (`DB_STATEMENT_TIMEOUT_MS`, `DB_LOCK_TIMEOUT_MS`, `DB_IDLE_IN_TX_TIMEOUT_MS`, §12.2), so a stuck transaction cannot hold the global audit lock or a row lock indefinitely; a statement that hits a limit fails with a database error, which the worker's loop and lease logic treat like any database blip (the lease expires, the operation is reconciled, §10.5) and which intake answers with a retryable 5xx.

`deploy/db_roles.sql` creates the three roles and the grants. In Compose, set `DB_USER=gateway_app` for the services and `DB_MIGRATE_USER=gateway_migrate` for the migration step (`entrypoint.sh`); run `primero_purge` with `DB_USER=gateway_maint`. The bundled `db` service creates a single owner role, so it suits development and small installs; the production target is a PostgreSQL prepared with the roles.

`deploy/db_roles.sql` creates the three roles and the grants. Migration 0003 adds a trigger that rejects `UPDATE` and `DELETE` on `primero_audit_event` unless the transaction has set `primero.audit_purge = on` and, when `gateway_maint` exists, the session user is a member of it. Because the trigger is owned by `gateway_migrate`, the app role cannot drop it. Run `manage.py migrate` as `gateway_migrate` and the application and worker as `gateway_app`.

---

## 14. Observability

### 14.1 Logs

- **Format:** `LOG_FORMAT=json` (the default outside development) writes one JSON object per line to stdout, the event stream a platform collects (twelve-factor app, factor XI); `text` keeps readable lines for development. The Django loggers and gunicorn (`gunicorn.conf.py`) share one configuration, built by `primero/observability/logging.py`.
- **Fields:** `ts` (ISO 8601, UTC), `level`, `logger`, `msg`, and, only when present, `request_id` (from `X-Request-ID`, set per request by `RequestContextMiddleware`), `operation_id`, `referral_ref`, `worker_id`, `step`, `http_status`, `error_class`, `duration_ms`. The optional fields come from `extra={...}` on the log call and only as short scalars; a dict, list or object is dropped, never serialised.
- **Never logged:** names, narrative, ABR, phone numbers, payloads, tokens, exception messages, local variables. Both formats go through the redacting filter; the JSON `msg` is redacted and an exception is its class names and stack frames only (`exc`).
- **Alerts without the worker:** `manage.py primero_scheduler --loop` (the Compose `scheduler` service) evaluates the alert rules and also opens `worker_absent` when no worker heartbeat is fresh, so a dead worker still raises an alert. Every loop that runs outside a request (scheduler, alert command, worker, maintenance) drops a dead database connection at the top of each pass (`close_old_connections()`), so a database restart is survived.
- INFO for lifecycle events, WARNING for retries, ERROR for failures and alerts.

### 14.2 Metrics

`GET /metrics` returns the Prometheus text exposition format (version 0.0.4), rendered without a client library: the gateway runs several processes, so a per-process registry would be wrong, and every value is read from PostgreSQL (or the shared cache) when Prometheus scrapes. The endpoint is **off (404) until `PRIMERO_METRICS_TOKEN` is set**; then it needs `Authorization: Bearer <token>` (constant-time comparison) and nginx limits the path to the monitoring network (§16.2). Labels are fixed enumerations (status, type, step, outcome, needs-action code, alert kind): a referral reference, operation id or any case content is never a label or a value. Counters derived from tables can fall when `primero_purge` removes rows or an operator re-queues a failed operation; Prometheus treats that as a counter reset.

| Metric | Type | Meaning |
|---|---|---|
| `primero_queue_depth{status}` | gauge | Operations by status (every status is always present) |
| `primero_unresolved` | gauge | Operations with an uncertain outcome |
| `primero_oldest_due_seconds` | gauge | Age of the oldest queued operation that is due (0 when none) |
| `primero_operations_total{type,status}` | counter | Operations that reached `delivered`, `failed` or `cancelled` |
| `primero_attempts_total{step,outcome}` | counter | Delivery attempts |
| `primero_needs_action{code}` | gauge | Operations needing a person, by code |
| `primero_circuit_state` | gauge | 0 closed, 1 half_open, 2 open |
| `primero_worker_last_heartbeat_seconds` | gauge | Seconds since the freshest worker heartbeat (-1: none ever) |
| `primero_workers_alive` | gauge | Workers with a fresh heartbeat |
| `primero_auth_failures_total{kind}` | counter | Failed authentications, `client` or `admin` (a shared-cache counter: it restarts if the cache is flushed) |
| `primero_open_alerts{kind}` | gauge | Open alerts by kind |

Suggested Prometheus alerts: `primero_worker_last_heartbeat_seconds > 120`, `primero_oldest_due_seconds > 600`, `primero_circuit_state == 2` for 15 minutes, `primero_queue_depth{status="needs_action"} > 0` for 4 hours, `increase(primero_auth_failures_total[10m]) > 10`. The gateway's own alerts (§14.4) remain the primary channel; these cover the case where the whole gateway host is gone. Not exported: HTTP duration histograms and token renewals.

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
| `gateway_down` | Raised by `primero_watchdog` outside the gateway (§14.5); not stored in the gateway database |
| `callback_failed` | A callback to a client was given up (attempts or age limit); one alert per client, resolved by the next delivered callback |
| `backlog_draining` | Informational: an outage ended and *n* operations are queued for delivery; resolved when the drain finishes |
| `config_drift` | Drift check failed |
| `audit_chain_broken` | Verify job fails |
| `needs_action` | One operation enters `needs_action`; resolved when it leaves that state |
| `auth_failures` | Failed OPENCHS client authentications reach `PRIMERO_AUTH_FAIL_ALERT_THRESHOLD` within `PRIMERO_AUTH_FAIL_WINDOW_MINUTES` |
| `admin_login` | Failed admin sign-ins reach the same threshold within the same window |
| `destination_configuration` | A destination's connection settings or named secret variables cannot build a connector; its sending is held |
| `source_configuration`, `route_configuration`, `route_mapping_configuration` | A source, route or route mapping is incomplete or invalid, so referrals for it cannot be routed |
| `reference_configuration` | An OPENCHS reference connection cannot be used (settings or credential variable) |
| `reference_drift` | A refreshed OPENCHS reference list no longer matches the approved one |
| `rest_progress_unavailable` | Status polling of a REST destination fails |
| `rest_progress_unmapped` | A REST destination reports a status the approved mapping does not translate |

**Implementation notes (alerts).** Notifications go out when an alert opens (after the transaction commits) and when the evaluator finds an open alert not notified for `PRIMERO_ALERT_RENOTIFY_MINUTES`. `last_notified_at` is set only when at least one channel accepted the message; if all fail, the next evaluation retries. A "Resolved" message goes to the same channels when an alert that was notified clears, unless `PRIMERO_ALERT_NOTIFY_RESOLVED` is off; an alert that never reached a channel sends none. A message holds only `event` (`opened` or `resolved`), `kind`, `dedup_key`, `occurrences`, `opened_at`, `resolved_at`, `environment` and the admin link; a failed delivery is logged by error class and never raised. `circuit_open` is notified only after `PRIMERO_CIRCUIT_ALERT_MINUTES`; the 4 h and 24 h escalations are separate alerts (`circuit_open:4h`, `circuit_open:24h`). `worker_down` is raised per stale heartbeat row by a surviving worker; rows older than 24 h are purged. `operation_failed`, `needs_action` and `config_drift` are raised where they happen; per-operation alerts are resolved by the evaluator once the operation leaves that status. `backlog_draining` is opened by the outage recovery (§10.6) and resolved when the drain ends, not by the evaluator; `audit_chain_broken` is raised and resolved by the audit chain verification, which the scheduler runs once a day and `primero_check --audit` runs on demand.

### 14.5 Gateway-down watchdog

A stopped gateway cannot alert about itself. `manage.py primero_watchdog` runs every minute from cron on **another machine**. It calls `PRIMERO_WATCHDOG_HEALTH_URL` and counts the gateway as down when the host is unreachable, the call times out, the answer is not 200, the database is unavailable or the worker heartbeat is stale. After 2 failures in a row (`--failures`) it sends `gateway_down` on the alert channels, repeats it every `PRIMERO_ALERT_RENOTIFY_MINUTES`, and sends a resolved message when the gateway recovers. It keeps its state in a local JSON file (`--state-file`), not in the gateway database, and exits 1 while the gateway is down. Messages carry the kind, a reason code, times and the environment name only. To see the worker detail from outside the internal network, set `PRIMERO_WATCHDOG_KEY_ENV` to the name of a variable holding a client key. A crontab example is in [SETUP_AND_SUPPORT.md](SETUP_AND_SUPPORT.md).

### 14.6 Readiness check

`manage.py primero_readiness [--json]` is a read-only pre-go-live check. It prints OK or FAIL for each check, with names and states only, and exits 1 when any check fails. It records no drift result, opens no alert and writes no audit event.

| Check | Passes when | Fix for a FAIL |
|---|---|---|
| `database` | Reachable and no pending migration | `manage.py migrate` |
| `settings` | Required settings and the named secret variables are present | Set the named variable |
| `payload_keys` | `PRIMERO_PAYLOAD_KEYS` and the UUID namespace parse | Correct the secret |
| `mapping` | A mapping is active and valid, with at least one active service | `primero_mapping activate` |
| `primero` | An authenticated read-only `GET` of the forms succeeds (the built-in mock in mock mode) | Credentials, URL or network |
| `drift` | The drift check (§8.4.5) finds nothing that blocks | The status page lists the findings |
| `client_credential` | An active, unrevoked OPENCHS client key exists | `primero_client_key create <name>` |
| `permission_groups` | The operator and viewer groups exist | `manage.py migrate` |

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
| `backend` | Gateway image; `gunicorn gateway.wsgi` (logging in `gunicorn.conf.py`) | Runs `manage.py check` and the migrations on start; published on `127.0.0.1` only |
| `primero_worker` | Same image; `python manage.py primero_worker` | `restart: unless-stopped`; `stop_grace_period: 60s`; `SKIP_MIGRATIONS=1` |
| `scheduler` | Same image; `python manage.py primero_scheduler --loop` | Alert evaluation independent of the worker, the display-ID backfill (§10.6), the case progress poll when enabled (§8.12) and the daily audit chain verification (`audit_chain_broken`); `SKIP_MIGRATIONS=1` |
| `callbacks` | Same image; `python manage.py primero_callbacks --loop` | Status callbacks to OPENCHS (§6.4); idle while no client has the callback enabled; `SKIP_MIGRATIONS=1` |
| `db` | `postgres:16.15-alpine` (pinned) | encrypted volume; backups |
| `redis` | `redis:7.4.12-alpine` (pinned), no persistence, 64 MB cap | Rate-limit counters only; port not published |
| `nginx` | `nginx:1.27-alpine` (`docker-compose.prod.yml`) | TLS, allow-lists, body limit, admin protection; fixed address `172.28.10.2` on the Compose network (§16.2) |
| `maintenance` | Same image; `sh deploy/maintenance.sh` (`docker-compose.prod.yml`) | The daily `primero_purge` at `PURGE_HOUR_UTC`, run with `DB_USER=MAINT_DB_USER` (`gateway_maint`, §16.6); `SKIP_MIGRATIONS=1` |

`docker-compose.yml` is production-shaped (pinned images, no source mount, loopback ports, base requirements). Local development adds `docker-compose.override.yml` automatically (source mount, dev requirements, reload) with `.env.dev.example`; production runs `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build` with `.env.example` filled in (the production file adds `nginx` and `maintenance` and is never combined with the development override). The backend stays published on `127.0.0.1` only; `ALLOWED_HOSTS` lists the public name and `localhost` (the container health check), and Django trusts `X-Forwarded-Proto` for HTTPS and `X-Real-IP` only from `PRIMERO_TRUSTED_PROXY_IPS=172.28.10.2`.

**Secrets in production.** `docker-compose.prod.yml` mounts one Docker secret per file from `deploy/secrets/` (override with `SECRETS_DIR`) at `/run/secrets/<name>` and sets the matching `<NAME>_FILE` variable on `backend`, `primero_worker`, `scheduler` and `callbacks`, blanking the plain `<NAME>` (§12.5). The files are `gateway_secret_key`, `gateway_db_password`, `gateway_migrate_db_password`, `gateway_maint_db_password`, `primero_username`, `primero_password`, `primero_payload_keys` and `primero_uuid_namespace`. Create them with mode 0400 or 0440 and never commit them. The `maintenance` service gets only `gateway_secret_key` and `gateway_maint_db_password`.

### 16.2 nginx

`deploy/nginx/gateway.conf` is the complete configuration; `allow-openchs.inc` and `allow-ops.inc` hold the allow-lists (documentation addresses from RFC 5737 until the deployment replaces them). `docker-compose.prod.yml` mounts the directory as `/etc/nginx/conf.d` and the certificate directory (`TLS_DIR`) as `/etc/nginx/tls`. The file parses: `docker run --rm --add-host backend:127.0.0.1 -v <deploy/nginx>:/etc/nginx/conf.d:ro -v <tls dir>:/etc/nginx/tls:ro nginx:1.27-alpine nginx -t`, with a throw-away self-signed certificate that is never committed.

What it enforces:

- **TLS:** the Mozilla "intermediate" profile (TLS 1.2 and 1.3, ECDHE with AEAD ciphers, no session tickets; the DHE suites are left out so that no dhparam file is needed), HSTS, `nosniff`, `X-Frame-Options: DENY`, and a Content-Security-Policy that allows scripts only from the gateway itself (the admin has no inline scripts). Plain HTTP only redirects and serves ACME challenges; unknown host names are refused without a response (`return 444`, `ssl_reject_handshake`). OCSP stapling is documented in the file and is switched on with a CA-issued certificate.
- **Who may call what:** `/api/primero/` (which includes the health probe) only from the OPENCHS and the operator/monitoring addresses; `/metrics`, `/admin/` and `/static/` only from the operator network; every other path answers 404 (the development mock is never published). Allow-lists are the first layer; the client key, `allowed_ips` per key and the admin login are the next.
- **Limits:** `client_max_body_size 256k` (§6), header and body timeouts of 10 s, `limit_req` zones per source address (API 20 r/s, admin 5 r/s, metrics 2 r/s; 429 when exceeded) and a connection limit, with the gateway's per-client throttle behind them.
- **Proxying:** HTTP/1.1 keep-alive upstream, connect 5 s, send 30 s, read 60 s; `X-Forwarded-For` and `X-Real-IP` are overwritten with the peer address (nginx is the edge), `X-Forwarded-Proto`, `X-Forwarded-Host` and `X-Request-ID` are set (a well-formed caller id is kept), and a failed POST is never replayed on another upstream (`proxy_next_upstream off`).
- **Quiet:** `server_tokens off`; the access log is one JSON line per request with the path and no query string.

```nginx
ssl_protocols TLSv1.2 TLSv1.3;
ssl_prefer_server_ciphers off;
ssl_session_tickets off;
add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

client_max_body_size 256k;          # section 6: requests are small; Django enforces the same limit
proxy_set_header X-Real-IP $remote_addr;             # trusted by the gateway only from PRIMERO_TRUSTED_PROXY_IPS
proxy_set_header X-Forwarded-For $remote_addr;       # nginx is the edge: overwrite, never append a client value
proxy_set_header X-Forwarded-Proto $scheme;          # Django: SECURE_PROXY_SSL_HEADER
proxy_set_header X-Forwarded-Host $host;
proxy_set_header X-Request-ID $gw_request_id;
proxy_read_timeout 60s;
proxy_next_upstream off;            # never replay a POST on another upstream

location /api/primero/ {
    include /etc/nginx/conf.d/allow-openchs.inc;
    include /etc/nginx/conf.d/allow-ops.inc;
    deny all;
    limit_req zone=gw_api burst=40 nodelay;
    proxy_pass http://gateway_backend;
}

location = /metrics {
    include /etc/nginx/conf.d/allow-ops.inc;
    deny all;
    limit_req zone=gw_ops burst=5 nodelay;
    proxy_pass http://gateway_backend;
}

location /admin/ {
    include /etc/nginx/conf.d/allow-ops.inc;
    deny all;
    limit_req zone=gw_admin burst=10 nodelay;
    proxy_pass http://gateway_backend;
}
```

### 16.3 Project files outside the `primero/` app

| File | Content |
|---|---|
| `gateway/settings.py` | Environment-driven settings, the `PRIMERO` settings block, security headers, logging (redacting filter added with #43) |
| `gateway/urls.py` | `api/primero/v1/`, admin, and the mock Primero API only when `PRIMERO_MOCK_ENABLED` (refused unless `DEBUG`) |
| `requirements/base.txt`, `requirements/dev.txt` | Pinned runtime and test dependencies, kept free of known advisories (`pip-audit` in CI, Dependabot for pip, Docker, Compose images and workflow actions) |
| `Dockerfile`, `entrypoint.sh` | Non-root image; database wait; migrations skipped when `SKIP_MIGRATIONS=1` |
| `docker-compose.yml`, `docker-compose.prod.yml` | The stack (`db`, `redis`, `backend`, `primero_worker`, `scheduler`, `callbacks`); the production file adds `nginx` and `maintenance` |
| `deploy/db_roles.sql` | Database roles, grants and per-role session limits (§13.3) |
| `deploy/backup.sh`, `deploy/restore.sh`, `deploy/maintenance.sh` | Encrypted backup with retention, restore into a database, the daily purge loop (§16.6) |
| `scripts/restore_drill.sh`, `scripts/key_fingerprint.py` | The scripted restore drill; the standalone key fingerprint tool (§16.6) |
| `.env.example` | The variables, with placeholder values only |
| `deploy/nginx/` | `gateway.conf` and the two allow-list files (§16.2) |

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
| Rotate payload encryption key | Add the new key first in `PRIMERO_PAYLOAD_KEYS` → restart → `primero_rotate_keys [--dry-run]` (re-encrypts held payloads and client callback secrets) → remove the old key |
| Retention purge | `primero_purge [--retention-days N] [--undelivered-payload-days N] [--dry-run]`, scheduled daily by the `maintenance` service as `gateway_maint` (§16.6); leaves a `purge_checkpoint` so the audit chain verifies |
| Evaluate alerts outside the worker | `primero_alerts [--loop]` (the `scheduler` service) |
| Status callback of a client | `primero_callback_config enable <client> <url>` (prints the secret once) / `rotate` / `disable` / `show` / `reencrypt`; sending: `primero_callbacks [--loop]` (the `callbacks` service) |
| Activate, roll back or list mappings | `primero_mapping activate --by A --approved-by B` / `rollback [--to HASH]` / `history` |
| Rotate the Primero password | File form: write the new file and `mv` it over the old one; no restart (§12.5). Plain environment variable: update it and restart the worker and backend |
| Check readiness before go-live | `primero_readiness [--json]` (§14.6) |
| Alert when the gateway is down | `primero_watchdog` from cron on another machine (§14.5) |
| Verify audit integrity | `primero_check --audit` |
| Check readiness, including the drift check | `primero_check --all` |
| Create an operator login for the admin | `primero_operator <username> [--viewer] [--by A]` (prints a one-time password) |
| Inspect a Primero instance and draft mapping rows | `primero_discover --out report.md` |
| Validate or show the mapping, export a code worksheet | `primero_mapping check\|show TABLE\|worksheet TABLE --out F [--codes JSON]` |
| Find every mapping mismatch for OPENCHS cases without sending | `scripts/openchs_send_referral.py --check <case ids>` (calls `POST /referrals/validate`) |
| Bulk retry after an outage or fix | `primero_ops retry --status failed\|needs_action [--code C] [--since ISO] --reason R [--dry-run]` |
| Re-check Needs Action operations after a mapping fix | `primero_ops revalidate --reason config_fixed [--code C] [--dry-run]` (recipient and service only; data problems are resubmitted from OPENCHS, §8.10) |
| Post-incident verification | `primero_ops verify-since <ISO datetime> [--dry-run]` (§10.7): read-only toward Primero, reports `case_missing` and `referral_missing` per operation (audited unless `--dry-run`) and exits non-zero on any finding. Used after a restore of either side (§16.6) |
| Fill missing display IDs now | `primero_backfill_display_ids [--batch N] [--dry-run]` (§10.6); normally the scheduler does it |
| Read case progress now | `primero_progress [--batch N] [--dry-run]` (§8.12); normally the scheduler does it when `PRIMERO_PROGRESS_ENABLED` is on |
| Fingerprints for escrow checks | `primero_keys fingerprint` and `primero_keys verify FILE` (§16.6) |
| Back up, restore, drill | `deploy/backup.sh`, `deploy/restore.sh BACKUP TARGET_DB`, `scripts/restore_drill.sh [--backup FILE]` (§16.6) |

### 16.6 Backup, restore, recovery objectives, escrow and availability

**Objectives.** These are the defaults. The hosting owner sets them at deployment:

| Failure | RPO (data lost at most) | RTO (back in service within) | How |
|---|---|---|---|
| Worker, web process or host restart | 0 | minutes | Queue and audit are in PostgreSQL; `restart: unless-stopped`; leases expire and uncertain steps are reconciled (§10.5) |
| Database failure with a replica or managed failover | 0 to seconds (synchronous or near-synchronous replica) | 15 to 30 minutes | Promote the replica, point `DB_HOST` at it, restart the services |
| Database lost, restore from base backup and WAL archive | 5 minutes (WAL archive interval) | 4 hours | Restore the last base backup, replay WAL to the chosen time (point-in-time recovery) |
| Database lost, only the daily dump exists | up to 24 hours | 4 hours | `deploy/restore.sh`; then OPENCHS resubmits what the dump lacks (§10.8) |
| Primero restored from its own backup | n/a | n/a | `primero_ops verify-since` finds missing cases; OPENCHS resubmits (§10.7) |

A loss inside the RPO is bounded by what OPENCHS still holds: it keeps every referral until the gateway acknowledged it and resubmits on a 404 status query (§10.8), and the deterministic case UUID makes a resubmission meet reconciliation instead of creating a second case. The audit trail of the lost window cannot be recovered, which is the reason to shorten the RPO with WAL archiving where the hosting allows it.

**Backups.**

- *Daily logical dump:* `deploy/backup.sh` runs `pg_dump` in custom format (`-Fc`), the standard PostgreSQL tool, with `--no-owner --no-acl` so it restores under any role. It writes `gateway-<UTC time>.dump.age` (or `.gpg`) and a `.sha256` file into `BACKUP_DIR` (mode 700), then deletes dumps older than `BACKUP_RETENTION_DAYS` (default 14), only after the new dump succeeded. It **refuses to run without an encryption recipient**: encryption happens on the host, with an asymmetric key (`age`, or GnuPG), so the host holds only the public part; the private key is escrowed apart from the host (below). `BACKUP_POST_HOOK` copies the file off the host (a second site is part of the plan). Schedule it from the host's cron or systemd timer, as a database role that can read every table (`gateway_migrate`).
- *Continuous WAL archiving (point-in-time recovery):* configured on the database, not in this repository: pgBackRest or WAL-G (or the managed service's own feature) with an archive interval of at most 5 minutes (`archive_timeout`) and a weekly full backup plus daily differentials. The logical dump stays as the independent, portable copy.
- *What the dump contains:* queued payloads (Fernet-encrypted), referral and operation metadata, the audit chain and the active mapping snapshots. It contains no client key in clear and no Primero password. The payloads are only readable with `PRIMERO_PAYLOAD_KEYS`, which is why those keys are escrowed separately.
- The `db` volume itself sits on an encrypted disk (§16.1); that protects the volume, not the copies, hence the encryption of the dump.

**Restore.** `deploy/restore.sh BACKUP_FILE TARGET_DB [--replace]` verifies the checksum, decrypts, creates the database and runs `pg_restore --exit-on-error` (a partial restore is a failure). It refuses the live database name unless `RESTORE_CONFIRM_LIVE=yes`. A database that will serve traffic then needs the grant section of `deploy/db_roles.sql`, `manage.py migrate` (a dump from an older release), `primero_check --audit`, and the recovery steps of §10.8.

**Restore drill.** `scripts/restore_drill.sh` is run after every change to the backup or restore procedure and at least once per quarter, with the date and the result recorded by the operator.

- `scripts/restore_drill.sh --backup FILE` (also for production): restore a real backup into the scratch database `gateway_drill`, run `primero_check --audit` (the hash chain must verify; any break fails the drill), print the row counts, run `primero_ops verify-since --dry-run`, and drop the scratch database.
- `scripts/restore_drill.sh` (development stack, mock Primero, synthetic data): deliver R1, back up, deliver R2, restore the older backup into the scratch database, verify the audit chain, run `verify-since` for the window (R1 must be present in Primero), then do what OPENCHS does after the backup point (§10.8): rotate the client key in the restored copy, resubmit R2 with the same `Idempotency-Key` and body, run the worker once, and check that Primero still holds one case for R2's deterministic UUID and count the referral transitions on it. The run fails if the audit chain does not verify, if R2 is not delivered again, or if the case carries more than one referral.
- **Referral after a restore.** The case is never duplicated (the create meets a 409 and goes on to the referral step). The resubmission receives a new `referral_ref`, so read-before-refer (§8.7) also accepts a referral on the case whose `notes` match the mapping's `notes_template` with any gateway `referral_ref` (`LSR-` + ULID) for the same recipient and service. That is safe because the case UUID is per OPENCHS referral and a case gets at most one gateway referral (§6.3). The drill checks that the case ends with exactly one referral.

**Key and namespace escrow.** Without `PRIMERO_PAYLOAD_KEYS` the queued payloads and the callback signing secrets in any backup are unreadable; without `PRIMERO_UUID_NAMESPACE` a rebuilt gateway derives different case UUIDs, so a resubmission would create second cases in Primero. Both must therefore survive the loss of the gateway host.

1. *What is escrowed:* every key of `PRIMERO_PAYLOAD_KEYS` that still protects a stored payload or a client callback signing secret (all ids listed while a rotation is open; after `primero_rotate_keys` completed, the newest plus the previous one for as long as backups made before the rotation are kept), and `PRIMERO_UUID_NAMESPACE`. Also the age or GnuPG private key that opens the backups, and the database role passwords. Nothing else.
2. *Who holds it:* three named custodians from different roles (the hosting owner's security officer, the Ministry's data protection focal person and the OPENCHS technical lead), never the people who operate the gateway day to day. The two payload secrets and the backup private key are each split with Shamir's secret sharing (`ssss`, `gfshare` or `age` with a passphrase split) into 5 shares, any 3 of which rebuild the secret; each custodian keeps shares on offline media in a sealed, signed envelope in a safe, and no custodian holds 3.
3. *Recording:* the escrow record holds, per secret, its id, the date, the custodians and the **fingerprint**: the first 16 hex characters of SHA-256 over a fixed label and the secret (`primero/crypto/fingerprint.py`). A fingerprint is one-way, so the record itself is not a secret. `manage.py primero_keys fingerprint` prints them for the running configuration (`payload_key:<id> <fp>`, `uuid_namespace <fp>`).
4. *Verifying a copy without exposing it:* a custodian rebuilds or reads the escrowed copy on an offline machine and runs `printf '%s' "$SECRET" | scripts/key_fingerprint.py fernet|namespace` (standard library only; the secret comes through standard input, never an argument), then compares the 16 characters with the escrow record. The gateway compares its own configuration with the record: `manage.py primero_keys verify RECORD_FILE` exits non-zero on any mismatch or missing id, which finds a rotation that was not re-escrowed. Run the comparison at each escrow review (at least yearly), after every key rotation (§16.5), and as part of the restore drill.
5. *Using it:* rebuilding needs 3 custodians together, recorded in the escrow log; afterwards the secret is rotated if it left the vault for any reason other than a drill.

**High availability.** The honest design is a single active delivery group with PostgreSQL as the one source of truth:

- *One active worker group.* More than one worker is safe (claims use `FOR UPDATE SKIP LOCKED`, leases and the single-flight circuit probe, §11), and two give availability against a process crash on one host. The expected volume (§15) never needs more.
- *The database is the only stateful component.* Run it as a managed PostgreSQL with automatic failover, or a primary with a streaming replica (synchronous when the RPO must be 0) and a failover tool (Patroni, repmgr or the provider's). The gateway reconnects by itself: loops outside requests drop dead connections at every pass (§14.1), the worker backs off, and the API answers 503 `not_ready` until the database is back. Redis holds only rate-limit counters and is rebuilt empty.
- *Several web processes* run behind nginx (`--workers 3` or more backend replicas); they are stateless.
- *What fails over without a person:* a web, worker or scheduler process or container (restart), a database failover that keeps the DNS name or address (reconnect), Redis (counters restart empty; the limits fail closed in the process meanwhile).
- *What needs a person:* promoting a replica or restoring a backup when the database is lost and the platform does not fail over; repointing `DB_HOST`; the escrowed keys (custodians); a Primero outage longer than the retry budget (`needs_action` operations, §10.3); re-supplying referrals that a restore from an older point lost (OPENCHS resubmits, §10.8); and the decision to resume after a split-brain, which the design avoids by allowing only one primary.
- *Not provided:* an active-active gateway in two sites. The audit chain and the queue assume one writer.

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

The mock mirrors real Primero v2.16 (§7): HTTP Basic or a session cookie (no token in the login response) or an IdP Bearer token (`/_idp/token` stands in for the provider); `{status, resource, detail?, message}` errors with no `code`; Devise's own 401 body; the 6-failure account lockout; `DELETE /tokens` expiring every session of the user; create answering 204 with a client id and 200 without (never 201); a lowercase-hex `id` and `unique_id` requirement; silent dropping of unknown or unwritable fields and of every form field when `module_id` is missing; 422 with JSON pointers for a bad option, number or UUID; PATCH merging rows by `unique_id` (appending rows without one) and returning only the changed fields; `GET ?fields=` limited to readable fields; referral create answering 200 with the transition, with the consent check, the recipient check, **no uniqueness check**, and `notes` exposed in the list; `refer-to` needing `record_module_id`; `forms` ignoring `per`; `primero` as the public probe; CSRF on cookie sessions (a `CSRF-TOKEN` cookie on every response that passes authentication, `X-CSRF-Token` required on writes including the login, the token dropped at login, Basic and Bearer exempt); 403 for an existing record outside the role's scope and 404 for a missing one; 32-bit numeric range; create without an id answering 200 with the record; lookups paged at 20 (cap 1000) and locations at 100 (no cap), unordered unless `order_by` is given; 413 above 50 MB.

Selected per request with the `X-Mock-Scenario` header, or globally with `PUT /_scenario`:

| Scenario | Behaviour |
|---|---|
| `ok_204` | Default. Create returns 204 (the real answer when the client supplies the id) |
| `lost_after_commit[:ms]` | Persists, then stalls past the read timeout (create, patch and refer) |
| `timeout_before_commit[:ms]` | Stalls past the read timeout, then 503, without persisting (create, patch) |
| `refer_lost_response[:ms]` | **Refer:** the referral is committed, the response is lost |
| `refer_504_after_commit` | **Refer:** the referral is committed, the proxy answers 504 |
| `refer_500_before_commit` | **Refer:** 500 without committing |
| `refer_stall[:ms]` | **Refer:** a slow Primero, to hold a worker mid-request |
| `bad_credentials` | Every credential check fails and counts toward the lockout |
| `csrf_off` | `PRIMERO_USE_CSRF_PROTECTION=false`: no CSRF cookie, no check (CSRF is on without a scenario) |
| `case_out_of_scope` | Existing cases answer 403 on read, patch and referrals (the role cannot read them); missing cases stay 404 |
| `unstable_order` | Lookup and location pages rotate their rows on every call unless `order_by` is given |
| `token_expire_mid:<n>` | A session or token expires after n calls |
| `unauthorized_always` | 401 on every call |
| `unprocessable:<field>` | 422 with a JSON pointer |
| `unwritable:<f1\|f2>` | The role cannot write those fields: silently dropped |
| `forbidden` | 403 |
| `unavailable_n:<k>` | 503 for k calls, then OK |
| `down_for:<seconds>` | 503 on every endpoint for a period |
| `slow:<ms>` | Responses delayed |
| `rate_limited[:s]` | 429 with `Retry-After` |
| `locked_for_configuration[:s]` | 503 `LockedForConfigurationUpdate` with `Retry-After` |
| `referral_refused` | Refer 422 on `transitioned_to` |
| `lookup_label_changed` | Lookups return a changed label (drift test) |

Test helpers (`mock_primero.store`): `requests_made()` (every call, to assert that no `DELETE /tokens` and no forms probe happens), `referral_count()`, `failed_logins()`, `create_case()`/`add_referral()` to seed what a restored Primero already holds (an existing referral after a 409), and the two-worker lease-expiry test (`tests/test_delivery_safety.py`).

### 17.3 Key test cases

| Area | Cases |
|---|---|
| Mapping | Every rule; missing required → issue, never a default; unmapped code → issue; anonymous reporter strips reporter fields; deny-list violation raises; protected targets refused on update; name splitting edge cases (one word, three or more words, extra spaces); date formats (epoch, ISO, invalid, future); ABR structure; OPENCHS `0` treated as not recorded; CSV code tables (every validation error, Excel BOM/CRLF); activation: a file edit changes nothing until `activate`, an invalid file is refused and never stops the runtime, rollback and history, the production gate and two-person rule, provenance columns, the reporter guard |
| Intake | Idempotent replay returns the same body; same key with a different body → 422; concurrent duplicates → one row; validation returns every issue at once; dry run (`/referrals/validate`) stores and sends nothing; inactive service → 422; withdrawn consent on Send Update → 422; error envelope for every status, including unknown `/api/` paths; auth and IP negatives; throttling |
| Worker | Each step transition; retry schedule exactness; exhaustion → failed + alert; 422 → needs_action without retry; 401 → one re-login then pause; circuit opens and closes; graceful shutdown |
| Duplicates | Lost response, conflict, crash after send (lease sweep), double worker, update before create, resubmission after a gateway database restore (deterministic UUID): **zero duplicate cases in all** |
| Outages | Primero down for longer than the whole retry schedule: the circuit opens, no retries are consumed, nothing reaches `failed`, and everything is delivered in order at the drain rate after recovery. Gateway web down: OPENCHS resubmits with the same key and one operation results. Worker down, then restarted. Database unavailable mid-operation: the step is not recorded → lease expiry → reconcile, no duplicate. OPENCHS callback receiver down: the outbox delivers after recovery; `changed_since` catch-up works |
| Audit | Chain verifies; tampered row detected; allow-list drops unknown keys; no sensitive values in any log line across the whole suite (log-capture assertion) |
| Security | TLS failure refuses; no `verify=False` anywhere (static check); admin actions need group membership; no payload exposure in admin |
| Data lifecycle | Payload nulled on delivery; purge respects retention and leaves a verifiable chain |

### 17.4 Lesotho verification script

These are the Level 3 checks. Results are recorded in [evidence/lesotho-results.yaml](evidence/lesotho-results.yaml). The scenarios still to run on the Lesotho system are scheduled for completion by 15 January 2027 with `scripts/replay_scenario.py`. Automated mock evidence is recorded separately.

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
- synthetic end-to-end referrals, including outage simulation (worker stopped or network blocked). Lost-reply and timeout faults are proven on the mock (§17.2).

---

## 18. Verification and decisions

### 18.1 Verified on Primero source and the Lesotho test system

Each assumption about Primero is checked against Primero's source (tags `v2.16.0` and `v2.16.0.2`, and `main`, identical for every file cited). Source cannot show configuration (forms, roles, authentication mode), so those points were checked on the Lesotho test system: a BITZ test account on the Lesotho CPIMS+ demo instance (Primero 2.16.0.2), basic authentication over HTTPS. The first successful call was on 1 December 2026. Between 1 and 22 December 2026 the gateway delivered 15 referrals there, all with consent given (8 emergency, 7 partial), for child protection, psychosocial support and formal education, each created, referred and its case number read back, with no duplicate case. It also delivered 13 updates: 10 with extra information, 2 corrections and 1 completing a partial referral. CPIMS+ reported 8 referrals accepted, 5 in progress and 1 rejected. `DELETE /tokens` is never called, because it would end the account's other sessions (§7.1).

**Authentication on Lesotho (§7.1):** basic authentication over HTTPS works on the test system. The gateway also supports bearer, identity-provider and session modes, chosen by configuration. The proxy must forward `Authorization` for Basic. Primero itself never issues a JWT.

| # | Item | Status | Basis / Lesotho result | Component |
|---|---|---|---|---|
| T-01 | Token request and where the JWT is returned | **Confirmed** | Native `POST /tokens` returns `{id, user_name, group_permission}` and a session cookie, **no token**; a token exists only in IdP mode and Primero never issues it. Lesotho: basic authentication works, so no token is needed | `client/auth.py` |
| T-02 | `POST /cases` with client `data.id` | **Confirmed** | Honoured, lowercase-hex UUID only; 204 with an id, 200 without; never 201 (`concerns/record.rb`, `permitted_field_service.rb`) | `client/api.py` |
| T-03 | Repeat create returns 409 | **Confirmed** | `RecordNotUnique` → 409, body has no `detail` (`error_service.rb`) | §8.5 |
| T-04 | Referral body fields | **Confirmed** | `ReferralsController#refer` permits an exact list (§7.2); `type_of_referral` and `agency` do not exist. Response 200 with the transition. **No uniqueness check upstream** | `client/api.py`, §8.5 |
| T-05 | PATCH merges subform rows by `unique_id` | **Confirmed** | `RecordMergeDataHashService`: matching id merges, new id appends, no id appends every time, `_destroy` deletes | §8.6, `note_entry` |
| T-06 | The integration account can read the cases it created and referred | **Confirmed** | The owner stays in `associated_user_names` and sees all referrals. Lesotho: the case number was read back on every case. The role should have scope `self` (a wider scope reads other cases) and `read` on cases | Reconciler |
| T-07 | Form-required fields enforced by the API | **Confirmed: not enforced** | The JSON schema has no `required`; a case with no name saves | `profiles.*.required` |
| T-08 | Target fields for ABR ID, narrative, helpline reference | **Decided** | Narrative: `notes_section`; helpline reference: `other_org_reference_no`; ABR ID: `other_id_no` with `other_id_type` "Birth registration number (ABR)". Field names are configuration. A field on a form the role cannot write is silently dropped by Primero and caught by the read-back | `case_rules` |
| T-09 | Recipient user per service; referral behaviour after acceptance | **Verified on Lesotho** | The recipient needs `receive_referral` for the module and must be enabled and verified. Recipients are set per environment; on the test system all 23 services route to the BITZ test account. Referrals were created and then referred 15 times with no duplicate case. Status read-back: 8 accepted, 5 in progress, 1 rejected | `services.*` |
| T-10 | Error body format | **Confirmed from source** | `{status, resource, detail?, message}`, no `code`; `detail` is JSON pointers for 422 | `client/http.py` |
| T-11 | TLS chain and network allow-listing | **TLS verified** | Lesotho: HTTPS with a valid public certificate. Allow-list addresses are set at deployment (§16.2) | `PRIMERO_CA_BUNDLE` |
| T-12 | Live forms and lookups match the mapping | **Verified on Lesotho** | The sex, yes/no, location and protection-concern tables were tested on the Lesotho system. The drift check keeps comparing the mapping with the live configuration (§8.4.5) | §8.4.5 |
| T-13 | Authentication mode, CSRF setting, Basic forwarding | **Verified on Lesotho** | Basic authentication over HTTPS works. `session` mode also works with CSRF on or off: double submit of the `CSRF-TOKEN` cookie in `X-CSRF-Token`, login included, token refreshed after login (§7.1; `application_api_controller.rb:12-13`, `csrf_protection.rb:60-77`, `devise.rb:18,100`, `primero_configure.rb:27`) | §7.1 |
| T-14 | Integration role may write the consent, reference and mapped fields | **Verified on Lesotho** | A write the role cannot make is dropped silently by Primero (`concerns/record.rb:119-130`). The client reads back every sent field after create and update and reports `FieldsNotSaved` (`needs_action`) naming the field IDs (§7.2). On Lesotho, 15 referrals and 13 updates were delivered and none was held | `client/api.py` |
| T-15 | `incident_details` | **Confirmed from source** | Create: inert embedded data, no Incident. PATCH: `Child#update_properties` pops it and creates or updates Incident records (`child.rb:255-283`), `GET` rebuilds it from them (`child.rb:408-418`); visible only with `view_incident_from_case` (`permitted_field_service.rb:164`). The client refuses it on create and refuses PATCH rows without a UUID `unique_id`. Not used by the mapping today | `client/api.py` |
| T-16 | Unstable page order of locations with equal timestamps | **Confirmed from source** | Without `order_by` the query has **no ORDER BY at all** (`order_by_property_service.rb:19-22`, `locations_controller.rb:8-15`; the same for lookups), so no timestamp is involved. The client sends `order_by=id&order=asc` (a primary key, `locations_controller.rb:71-73`). Locations also ignore the 1000 cap on `per` (`locations_controller.rb:51-53`) | `client/api.py` |
| T-17 | Stored form of dates and booleans in a read-back | **Verified on Lesotho** | The comparison accepts a date as the same day or instant in any notation, and booleans as `true`/`"true"`. No false `FieldsNotSaved` occurred on Lesotho | `client/api.py` |

### 18.2 Decisions taken

| Area | Decision |
|---|---|
| Primero | Test access is a BITZ test account on the Lesotho CPIMS+ demo instance (Primero 2.16.0.2), with basic authentication over HTTPS. The production integration account is configured the same way: any supported authentication mode, secrets from files, no code change. The integration role needs scope `self`, read and write on the mapped and consent fields and the notes form, refer, and no export. Recipient users are set per environment at deployment; on the test system all 23 services route to the BITZ test account |
| Ministry data | The mapping is `primero/config/lesotho.mapping.yaml` version `lesotho-1.0.0`. Its sex, yes/no, location and protection-concern tables are tested on the Lesotho system and approved for D3. Categories without their own row take "Other"; the case note carries the detail. Age is sent as recorded, never marked estimated. The full name is split into first, middle and last name. Required fields: standard profile name, sex, age and protection concern; emergency and partial profiles first name and sex. ABR ID goes to `other_id_no` with `other_id_type` "Birth registration number (ABR)", leading zeros kept. Not sent: reporter details (the Lesotho case form has no reporter fields), nationality, language, tribe, disability, school, household, marital status, perpetrator details and the supporting-material indicator. Perpetrator details, if ever added, are labelled as allegations (F-14) |
| Updates and lifecycle | Offered: extra information, completing a partial referral, and correction with a reason. Re-referral is not offered through the gateway. Once the case is in CPIMS+, the receiving caseworker refers it on to any further service from CPIMS+ itself, so the child keeps one case with its full history. Cancellation is not an update type. The gateway does not delete records: the case lifecycle stays in CPIMS+. Helpline agents may see the referral status and whether the case is open or closed, where case progress is switched on |
| OPENCHS | §6 is the contract. A client uses the status feed, the signed callback or both. A callback receiver verifies the signature and deduplicates on `webhook-id`. `confirmed_at` carries an offset |
| Hosting | Set at deployment by the hosting owner from these defaults (§16): recovery objectives as in the §16.6 table; WAL archive interval of at most 5 minutes with a weekly full and daily differential backup; daily encrypted dump kept 14 days and copied off the host; backup and payload keys held by three custodians from different roles, split 3 of 5; `gateway_maint` role from `deploy/db_roles.sql`; allow-list addresses and TLS certificate replace the documentation values (§16.2); a second factor for `/admin/`, where required, is enforced in front of nginx (§13.1) |
| Project | The change notes in §1.5 are part of this design. Case progress from Primero is off by default and switched on per environment (§8.12). The production hosting location is chosen at deployment (DSR-09). Every test environment uses the approved synthetic dataset, version 1.0 ([evidence/SYNTHETIC_DATASET.md](evidence/SYNTHETIC_DATASET.md)) |

---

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

An abbreviated illustration of the file's shape. The file in force is `primero/config/lesotho.mapping.yaml`.

```yaml
version: "lesotho-1.0.0"
module_id: primeromodule-cp
approval: {ministry_reference: "<reference>", approved_on: "<YYYY-MM-DD>", approved_by: "<role>"}

profiles:
  standard:  {required: [name_first, name_last, sex, age, notes_section, protection_concerns]}
  emergency: {required: [name_first, sex, notes_section]}
  partial:   {required: [name_first, sex]}

reporter_targets: [reporter_phone]             # reporter details are not sent on Lesotho

case_rules:
  - {target: name_first,  source: "case.clients[0].contact_fullname", transform: split_name.first}
  - {target: name_middle, source: "case.clients[0].contact_fullname", transform: split_name.middle}
  - {target: name_last,   source: "case.clients[0].contact_fullname", transform: split_name.last}
  - {target: sex,         source: "case.clients[0].contact_sex_id",   transform: "lookup:sex"}
  - {target: age,         source: "case.clients[0].contact_age",      transform: age_from_value}
  - {target: date_of_birth, source: "case.clients[0].contact_dob",    transform: epoch_or_iso_to_date}
  - {target: location_current, source: "case.clients[0].contact_location_id_2", transform: "lookup:location"}
  - {target: protection_concerns, source: "case.cat_id_4|case.cat_id_3|case.cat_id_2|case.cat_id_1",
     transform: "multi_lookup:protection_concern"}
  - {target: notes_section, source: case.narrative, transform: "note_entry:Helpline report"}
  - {target: other_org_reference_no, source: case.id, transform: trim}
  - {target: telephone_current, source: "case.clients[0].contact_phone", transform: trim}
  # referral.abr_id goes to other_id_no with other_id_type "Birth registration number (ABR)"

lookups:
  # A table is an inline dict, or the path of a CSV worksheet next to this file.
  sex: lesotho/sex.csv
  protection_concern: lesotho/protection_concern.csv
  location:
    "LS-CC-07": {primero_id: "<location code>", expected_label: "<name>", approved: true}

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
  re_referral: {enabled: false}

protected_targets: [status, workflow, owned_by, assigned_user_names, approval_status_case_plan,
                    approval_status_closure, referred_users, transferred_to_users]
never_send: [plan, case_plan, recordings, attachments, photos, documents, file_links, token]

retry: {intervals_minutes: [1, 5, 30, 120]}
flags: {supporting_material_indicator: false}
```

Example `lesotho/sex.csv` (a blank Primero column means known but unmapped; a referral carrying such a code is held):

```csv
openchs_code,openchs_label,primero_id,expected_label,approved
121,Male,male,Male,yes
122,Female,female,Female,yes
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
| #30, #33, #34 (OPENCHS-facing contract) | `api/`, `services/submission.py`, `services/queries.py`, `callbacks/` |
| #31, #32 (validation, ABR) | `mapping/engine.py`, `mapping/transforms.py` |
| #36 (design and interface) | This document (sections 6 and 18.1); `docs/API_GUIDE.md` |
| #37 (login, limited account) | `client/auth.py`, `client/http.py` |
| #38 (minimum data, mapping) | `mapping/`, `config/lesotho.mapping.yaml` |
| #39 (create referral, UUID) | `worker/executors.py: CreateReferralExecutor` |
| #40 (updates) | `worker/executors.py: SendUpdateExecutor` |
| #41 (queue, retries) | `worker/loop.py`, `worker/retry.py`, `worker/breaker.py` |
| #42 (no duplicates) | `services/submission.py`, `worker/reconcile.py`, claim/lease SQL |
| #43 (audit) | `audit/`, `crypto/`, `primero_purge` |
| #44 (admin, alerts) | `admin.py`, `alerts/`, status page |
| #45 (mock) | `mock_primero/` |
| Case progress (OD-01) | `services/progress.py`, `primero_progress`, `mock_primero/` (`_progress`), migration 0007 |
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
