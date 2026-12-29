# OPENCHS gateway API guide

This guide is for the OPENCHS developers who call the gateway. It walks through one referral from
validation to delivery with real requests and responses. The full contract, with every field rule and
error code, is section 6 of [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md); where this guide and the design
differ, the design is right and this guide is a bug.

The machine-readable specification of every endpoint is [openapi.yaml](openapi.yaml). The data
flow, guarantees and a "where to find what" table are in the reviewer overview at the start of the
design document.

Every response below was captured from the gateway running against its mock Primero (mapping
`mock-1.0.0`). All data is synthetic. Identifiers such as `operation_id`, `referral_ref` and
`request_id` differ on each run.

## 1. Basics

| Item | Value |
|---|---|
| Base path | `/api/primero/v1` |
| Authentication | `Authorization: Bearer ochs_<prefix>_<secret>`, a client key issued with `manage.py primero_client_key create <name>` (shown once) |
| Body | JSON, `Content-Type: application/json` |
| Idempotency | `Idempotency-Key` on every `POST` except `/referrals/validate`: 8 to 100 characters `[A-Za-z0-9_-]`, one key per agent confirmation. A missing or malformed key is `400 malformed_request` with the field `Idempotency-Key` |
| Limits | Body up to 256 KB, JSON nested at most 32 levels, `Content-Length` required (no chunked bodies). Submissions and status reads have separate rate limits |
| Tracing | Optional `X-Request-ID`; echoed back and written to the gateway logs. Every error carries `request_id` |
| Values in responses | The gateway never echoes case content (names, narrative, phone numbers, ABR ID) in a response, log or audit record |

| Method and path | Purpose |
|---|---|
| `GET /services` | Services that may be offered on the Refer screen |
| `POST /referrals/validate` | Dry run: every problem in one call; nothing stored or sent |
| `POST /referrals` | Create Referral: queue the case and referral for Primero |
| `GET /referrals/{referral_ref}` | Referral state and its latest operations |
| `POST /referrals/{referral_ref}/updates` | Send Update: more information, complete a partial referral, or a correction |
| `POST /referrals/{referral_ref}/consent` | Record a withdrawal or change of consent |
| `GET /operations/{operation_id}` | Status of one operation |
| `GET /operations?changed_since=<cursor>&limit=<n>` | Status feed: every change since the cursor |
| `GET /health` | Liveness and readiness |

## 2. List the services

```http
GET /api/primero/v1/services
Authorization: Bearer ochs_<prefix>_<secret>
```

```json
200 OK
{
  "mapping_version": "mock-1.0.0",
  "version": "mock-1.0.0",
  "services": [
    {"code": "child_protection_service", "name": "Child protection", "label": "Child protection", "active": true},
    {"code": "family_tracing_service", "name": "Family tracing and reunification", "label": "Family tracing and reunification", "active": true},
    {"code": "health_medical_service", "name": "Health and medical care", "label": "Health and medical care", "active": true},
    {"code": "legal_assistance_service", "name": "Legal assistance", "label": "Legal assistance", "active": false},
    {"code": "psychosocial_service", "name": "Psychosocial support", "label": "Psychosocial support", "active": true}
  ]
}
```

Offer only services with `active: true`. On the Lesotho mapping the codes are Primero's own service
IDs (for example `basic_psychosocial_support`, see [FIELD_MAPPING.md](FIELD_MAPPING.md)); read them
from this endpoint rather than hard-coding them. `version`/`name` are aliases of
`mapping_version`/`label`. A client key that is bound to approved destination routes sees one entry
per active route instead: `code` is the route code, `name` and `label` repeat it, `active` is `true`,
and `destination` and `mapping_version` are added to each entry (the top-level `mapping_version` and
`version` are `null`). Both shapes use the same fields, so a client that reads `code` and `active`
works with either.

## 3. Check a referral before sending it

`POST /referrals/validate` takes the same body as `POST /referrals`, needs no `Idempotency-Key`, and
always answers 200 when authenticated, so the agent sees every problem at once.

The request body (file `docs/evidence/test-data/REF-01_complete.json`):

```json
{
  "referral": {
    "openchs_referral_id": "SYN-REF-01-1",
    "service_code": "health_medical_service",
    "initiated_by": "agent.test01",
    "confirmed_at": "2026-12-01T09:00:00+02:00",
    "emergency": false,
    "partial": false,
    "reporter_anonymous": false,
    "supervisor_consulted": false,
    "abr_id": "",
    "consent": {"status": "given", "lawful_basis": "consent", "obtained_from": "child", "supervisor_authorised_by": null}
  },
  "case": {
    "id": "SYN-REF-01",
    "narrative": "Synthetic narrative for testing only. No real child or event is described.",
    "created_on": "1764572400",
    "cat_id_1": "362263",
    "reporter_phone": "0000000000",
    "clients": [
      {"contact_fullname": "Test Child Example", "contact_sex_id": "122", "contact_age": "12", "contact_location_id_2": "LS-CC-07"}
    ]
  }
}
```

```json
200 OK
{"valid": true, "mapping_version": "mock-1.0.0", "sending_blocked": false, "issues": []}
```

The same body with an unknown category and a five-digit ABR ID:

```json
200 OK
{"valid": false, "mapping_version": "mock-1.0.0", "sending_blocked": false,
 "issues": [{"path": "referral.abr_id", "code": "invalid_abr_id"}]}
```

The unknown category is not listed: the mock mapping has a `*` fallback row for categories, so it maps
to "Other". `sending_blocked: true` means the drift check is holding delivery: a valid referral is
then accepted but waits in the queue.

## 4. Create the referral

```http
POST /api/primero/v1/referrals
Authorization: Bearer ochs_<prefix>_<secret>
Idempotency-Key: sample-key-0001
Content-Type: application/json

<the body from section 3>
```

```json
202 Accepted
{
  "operation_id": "44bbca03-21cb-4147-bfb5-2e90eb53bfc1",
  "referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12",
  "status": "queued",
  "business_status": "not_confirmed",
  "progress": null,
  "status_url": "/api/primero/v1/operations/44bbca03-21cb-4147-bfb5-2e90eb53bfc1"
}
```

Store `referral_ref` against the OPENCHS case: every later call uses it. 202 means the gateway has the
referral safely in its queue; it does not mean Primero has it yet.

**Sending the same request again** (same key, same body), for example after a network timeout,
returns the original answer with **200** and queues nothing new:

```json
200 OK
{"operation_id": "44bbca03-21cb-4147-bfb5-2e90eb53bfc1", "referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12", "status": "queued", ...}
```

**The same OPENCHS referral under a new key** is refused, so a double click can never create two cases:

```json
409 Conflict
{"error": {"code": "duplicate_referral", "message": "This OPENCHS referral was already submitted.",
           "request_id": "8fb2a4d36afe45c29ab1855614a88787",
           "fields": [{"path": "referral.openchs_referral_id", "code": "already_submitted"}]}}
```

**Missing information** (file `REF-02_missing_information.json`: no name, sex or age):

```json
422 Unprocessable Entity
{"error": {"code": "validation_failed", "message": "The referral is missing required information.",
           "request_id": "5e72cdc559b443ff83c97aa8b20964a8",
           "fields": [{"path": "case.clients[0].contact_age", "code": "required"},
                      {"path": "case.clients[0].contact_fullname", "code": "required"},
                      {"path": "case.clients[0].contact_sex_id", "code": "required"}]}}
```

Structural problems (a missing narrative, a wrong type) are reported first. Mapping problems
(`unmapped_value`, `config_missing_target`) are reported once the structure is valid, so fix the
listed fields and check again.

## 5. Follow the operation

Poll `status_url`, or read the status feed (section 7).

```json
GET /api/primero/v1/operations/44bbca03-21cb-4147-bfb5-2e90eb53bfc1

200 OK   (before the worker has picked it up)
{
  "operation_id": "44bbca03-21cb-4147-bfb5-2e90eb53bfc1",
  "referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12",
  "type": "create_referral",
  "update_type": null,
  "status": "queued",
  "display_status": "Queued",
  "business_status": "not_confirmed",
  "progress": null,
  "primero_case_display_id": null,
  "attempts": 0,
  "needs_action": null,
  "updated_at": "2026-12-22T12:46:25.255890+00:00"
}

200 OK   (after delivery)
{
  ...
  "status": "delivered",
  "display_status": "Delivered",
  "primero_case_display_id": "MK-00001",
  "attempts": 1,
  "needs_action": null,
  "updated_at": "2026-12-22T12:46:25.526552+00:00"
}
```

Show `display_status` to the agent and `primero_case_display_id` once present (the number a
caseworker sees in CPIMS+). The statuses:

| `status` | `display_status` | Meaning | Final |
|---|---|---|---|
| `queued` | Queued | Waiting for the worker | no |
| `retry_wait` | Queued | A temporary failure (Primero down, timeout, rate limit); retried automatically on the mapping's schedule (1, 5, 30 and 120 minutes on the Lesotho mapping) | no |
| `sending` | Sending | Being sent now | no |
| `unresolved` | Needs Action | Primero may have saved the case but the reply was lost; the gateway checks Primero before sending again, so no duplicate is made | no |
| `delivered` | Delivered | Case created and referred in Primero | yes |
| `needs_action` | Needs Action | Primero refused it or a person must act; `needs_action.code` says why | until an operator retries it |
| `failed` | Failed | Retries used up; an operator can retry it | until an operator retries it |
| `cancelled` | Cancelled | Withdrawn, for example after consent was withdrawn | yes |

A referral that Primero refuses (here the mock rejects `name_first`):

```json
200 OK
{
  "operation_id": "7d734833-ea44-4235-aeb4-dc852aa22d10",
  "referral_ref": "LSR-01MAEWKTYDE3Y7NFCQBPC3W1NZ",
  "type": "create_referral",
  "status": "needs_action",
  "display_status": "Needs Action",
  "attempts": 1,
  "needs_action": {"code": "validation", "detail": "/name_first"},
  ...
}
```

`detail` names the Primero field, never its value. Section 10.3 of the design lists every code.

### Read the referral

`GET /referrals/{referral_ref}` returns the referral's state and the latest operation of each type
(`null` where there is none). It uses the status rate limit.

```http
GET /api/primero/v1/referrals/LSR-01MAEWKTEXHD5V0YEFJE8SZN12
Authorization: Bearer ochs_<prefix>_<secret>
```

```json
200 OK
{
  "referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12",
  "openchs_referral_id": "SYN-REF-01-1",
  "service_code": "health_medical_service",
  "linkage_state": "referred",
  "business_status": "not_confirmed",
  "progress": null,
  "consent": {"status": "given", "lawful_basis": "consent"},
  "emergency": false,
  "partial": false,
  "primero_case_display_id": "MK-00001",
  "latest_operations": {
    "create_referral": {"operation_id": "44bbca03-21cb-4147-bfb5-2e90eb53bfc1", "status": "delivered", "display_status": "Delivered", "...": "..."},
    "send_update": null
  }
}
```

`linkage_state` says how far the case is known to exist: `pending` (nothing confirmed yet),
`case_created`, `referred` (case created and referred; updates are accepted) or `unresolved` (the
gateway is checking Primero after a lost reply). Each entry of `latest_operations` has the shape of
section 5. `business_status` stays `not_confirmed` until the gateway reads the referral's status from
Primero; `delivered` never means the Ministry accepted the referral.

## 6. Send more information

An update adds to a referral that Primero already holds. The referral must have a confirmed Primero
case (`linkage_state` `referred`, see section 5).

```http
POST /api/primero/v1/referrals/LSR-01MAEWKTEXHD5V0YEFJE8SZN12/updates
Authorization: Bearer ochs_<prefix>_<secret>
Idempotency-Key: sample-key-u001
Content-Type: application/json

{"update": {"type": "supplementary_information", "reason": null, "initiated_by": "agent.test01"},
 "case": {"narrative": "Synthetic follow-up information for testing only."}}
```

```json
202 Accepted
{"operation_id": "6e887919-6b89-4f95-88cd-8998be48b3bd", "referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12",
 "status": "queued", "business_status": "not_confirmed", "progress": null,
 "status_url": "/api/primero/v1/operations/6e887919-6b89-4f95-88cd-8998be48b3bd"}
```

Request fields:

| Field | Rules |
|---|---|
| `update.type` | One of the four types below. A type the mapping disables is refused with `update.type: disabled` |
| `update.reason` | Required for `correction` (`update.reason: required` when blank). Up to 500 characters |
| `update.initiated_by` | Required. The agent, written to the audit trail |
| `update.service_code` | Accepted and ignored: an update always goes to the case the referral created, and no service is sent on an update. (On a routed source, a code that differs from the referral's route is refused with `update.route_code: mismatch`.) |
| `consent` | Optional. Same shape as on create; `obtained_from` is optional (missing or `null` is allowed). A `withdrawn` or `declined` status is refused, see below |
| `case` | Only the fields being added or changed. A key that no approved rule maps is `not_updatable`; a protected key is `protected_field`; an update that maps to nothing is `{"path": "case", "code": "required"}` |

| `update.type` | Enabled on the Lesotho mapping | Use | Rules |
|---|---|---|---|
| `supplementary_information` | yes | New information after the referral | The narrative goes in as a new case note |
| `complete_partial` | yes | Fill in a referral sent as `partial: true` | Fills only fields that are still empty in Primero, so a value a Ministry user entered meanwhile is kept. Identity fields (name, sex, age, date of birth) may be sent only with this type |
| `correction` | yes | Correct a field sent earlier | `reason` is required and is added as a "Correction" note |
| `re_referral` | no | Not offered as an update | Once the case is in CPIMS+, the caseworker refers it on to any further service from CPIMS+. One live referral is accepted per helpline case (see [KNOWN_GAPS.md](KNOWN_GAPS.md) section 1). The type is always refused with 422: `update.type: disabled` on the Lesotho mapping, `update.type: not_supported` where a mapping enables it (the mock mapping, used for the sample below) |

Re-referral is refused like this on the mock mapping:

```json
422 Unprocessable Entity
{"error": {"code": "validation_failed", "message": "The referral is missing required information.",
           "request_id": "88a4613a98b6443fb65e4d99f6289250",
           "fields": [{"path": "update.type", "code": "not_supported"}]}}
```

Other refusals specific to updates:

| Response | Field issue | Meaning |
|---|---|---|
| 409 `referral_not_linked` | none | The create has not reached Primero yet. Send the update again after the create shows Delivered |
| 422 `consent_withdrawn` | `consent.status: consent_withdrawn` | The referral's stored consent is `withdrawn` or `declined`. This wins over any `consent` in the request |
| 422 `validation_failed` | `consent.status: consent_withdrawn` | The request's own `consent` is `withdrawn` or `declined` (unless `vital_interests` with a named supervisor) |
| 422 `validation_failed` | `case.<key>: complete_partial_only` | An identity field sent with a type other than `complete_partial` |

Updates to one referral are delivered in the order they were accepted. After delivery the gateway
reads the changed fields back from Primero; a field Primero silently dropped becomes
`needs_action` with code `fields_not_saved`.

## 7. Status feed

```http
GET /api/primero/v1/operations?limit=2
```

```json
200 OK
{
  "data": [
    {"operation_id": "44bbca03-...", "referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12", "type": "create_referral",
     "status": "queued", "display_status": "Queued", "change": "status",
     "event_id": "9f725215-413f-42cb-967b-02b8b93bbeff", "occurred_at": "2026-12-22T12:46:25.246857+00:00",
     "openchs_referral_id": "SYN-REF-01-1", ...},
    {"operation_id": "44bbca03-...", "status": "sending", "display_status": "Sending", "change": "status",
     "event_id": "10ea57ac-bf91-45d1-bb15-f98ca7a19036", "occurred_at": "2026-12-22T12:46:25.292498+00:00", ...}
  ],
  "next_cursor": "WzEsIDMwNDk2MDMsIDJd",
  "has_more": false
}
```

Keep `next_cursor` and send it as `changed_since` on the next call. Each item is one change, in order;
`event_id` lets OPENCHS ignore one it has already applied. Clients that prefer push can have signed
callbacks instead (design section 6.4).

## 8. Withdraw consent

```http
POST /api/primero/v1/referrals/LSR-01MAEWKTEXHD5V0YEFJE8SZN12/consent
Idempotency-Key: sample-key-c001

{"status": "withdrawn", "lawful_basis": "consent", "supervisor_authorised_by": null, "recorded_by": "agent.test01"}
```

```json
200 OK
{"referral_ref": "LSR-01MAEWKTEXHD5V0YEFJE8SZN12",
 "consent": {"status": "withdrawn", "lawful_basis": "consent", "supervisor_authorised_by": null,
             "recorded_at": "2026-12-22T12:46:25.711415+00:00", "recorded_by": "agent.test01"},
 "business_status": "not_confirmed",
 "cancelled_operations": 0}
```

Anything still queued for the referral is cancelled (`cancelled_operations`), and later updates are
refused:

```json
422 Unprocessable Entity
{"error": {"code": "consent_withdrawn", "message": "Consent was withdrawn or declined.",
           "request_id": "424e53a5b2bc4926a8ad4b41538bfb06",
           "fields": [{"path": "consent.status", "code": "consent_withdrawn"}]}}
```

What was already delivered stays in Primero; the gateway does not delete records (see
[KNOWN_GAPS.md](KNOWN_GAPS.md)). Consent rules on create (declined, not obtainable, vital interests
with a supervisor) are in design section 6.3 and the CON scenarios of the
[test report](evidence/D3_TEST_REPORT.md).

## 9. Errors

Every error uses one envelope: `{"error": {"code", "message", "request_id", "fields"?}}`. The codes
are listed in design section 6.2 and are exactly those defined in the gateway's `primero/api/errors.py`.
Without a key, or with a wrong one:

```json
401 Unauthorized
{"error": {"code": "unauthenticated", "message": "Missing or invalid client key.",
           "request_id": "c99650f4429c4bab89cfdf463be5bbec"}}
```

A missing `Idempotency-Key` on a `POST`:

```json
400 Bad Request
{"error": {"code": "malformed_request", "message": "The request is not valid JSON or has the wrong types.",
           "request_id": "0b6d1e0f2c7a4a0f8e1d3f6a9c2b5d71",
           "fields": [{"path": "Idempotency-Key", "code": "required"}]}}
```

What OPENCHS should do with each:

| Response | Action |
|---|---|
| 202, or 200 on a repeat | Done; follow the operation |
| 400, 411, 413, 415, 422 | Fix the request (the agent or the integration); do not retry unchanged |
| 401, 403 | Configuration problem with the client key or source address; alert the OPENCHS administrator |
| 404 | Unknown `referral_ref` or `operation_id` for this client |
| 409 `operation_in_progress` | Retry the same request with the same key after a moment |
| 409 `duplicate_referral`, `case_already_referred` | Already submitted; use the existing `referral_ref` (for `case_already_referred` it is in `fields`) |
| 409 `referral_not_linked` | An update came before the create was delivered; send it again later |
| 422 `consent_withdrawn` | Consent was withdrawn or declined; stop sending updates |
| 422 `idempotency_key_reused` | The key was used with a different body; use a new key for a new request |
| 429 | Wait for `Retry-After` seconds, then retry with the same key |
| 500, 503 `not_ready`, network error, timeout | Retry with the **same** `Idempotency-Key` and body, with back-off. It is safe: the gateway never queues a request twice |

The complete list of codes is design section 6.2.

## 10. Health

`GET /health` needs no key. `?probe=live` checks the database only; without it the gateway also
checks the mapping, the secrets and a fresh worker heartbeat. It answers 200, or 503 when not ready.

```http
GET /api/primero/v1/health?probe=live
```

```json
200 OK
{"status": "ok", "checks": {"database": "ok"}}
```

```json
503 Service Unavailable
{"status": "not_ready", "checks": {"database": "ok", "worker": "stale", "circuit": "closed",
 "primero_configured": true, "mapping": "ok", "drift": "ok", "secrets": "ok"}}
```

The `checks` detail is shown only to an authenticated client or a caller on the internal networks
(`PRIMERO_HEALTH_DETAIL_NETWORKS`); everyone else sees only `{"status": ...}`. The checks hold states
only, never data.

## 11. Trying it

`scripts/replay_scenario.py` sends any file from `docs/evidence/test-data/` to a gateway and follows
the operation, printing statuses and codes only. See [evidence/README.md](evidence/README.md).
