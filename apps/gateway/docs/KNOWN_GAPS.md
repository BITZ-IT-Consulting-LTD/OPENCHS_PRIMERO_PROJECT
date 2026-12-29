# Known gaps and limitations

What the D3 gateway does not do, and what it does differently from what a reader might expect. Each item
says what happens and why. The decisions are listed in design section 18.2; this page is the delivery
view of them.

## 1. Re-referral

**Decision.** Re-referral is not offered through the gateway. Once the case is in CPIMS+, the receiving caseworker refers it on to any further service from CPIMS+ itself, so the child keeps one case with its full history.

**Behaviour.** `update.type: re_referral` is refused with `422` (`update.type: disabled` on the Lesotho
mapping). The gateway accepts one live referral for each helpline case: a second Create Referral with the
same `case.id` is refused with `409 case_already_referred`, and the existing `referral_ref` is returned,
so a second CPIMS+ case is never opened for the same child. Scenario UPD-04 in the
[test report](evidence/D3_TEST_REPORT.md) records the refusal of the update type.

**Reason.** A second referral is a separate decision by the agent, with its own consent and service. New
information about the same referral is sent with `supplementary_information`. The schema holds
`parent_referral_id` (design section 5.2), so linking referrals needs no data migration.

## 2. Record deletion

**Decision.** The gateway does not delete records in Primero, and the integration role is not given the
right to. The case lifecycle stays in CPIMS+.

**Behaviour.** When consent is withdrawn (`POST /referrals/{ref}/consent`), everything still queued for
the referral is cancelled and later updates are refused. A case already delivered stays in CPIMS+, where
the caseworker manages it. There is no OPENCHS endpoint to ask for a deletion.

**Reason.** Erasing a child-protection record is a case-management action. A delete sent automatically
from the helpline could remove a record a caseworker is acting on.

Inside the gateway, data is deleted by design:
- the encrypted payload, once an operation is delivered or cancelled;
- operation metadata, status events and old audit events, after the retention period
  (`primero_purge`, design section 5.3);
- workbench samples, after one day.

The audit chain stays verifiable after a purge.

## 3. Key and secret rotation

| Secret | Rotation today | Limitation |
|---|---|---|
| OPENCHS client key | `primero_client_key rotate <name>` issues a new key, audited | The old key stops working at once; there is no overlap window. OPENCHS must switch at the same moment. Requests refused in between can be resent with the same `Idempotency-Key`, so nothing is lost or duplicated |
| Payload encryption keys | Add the new key first in `PRIMERO_PAYLOAD_KEYS`, restart, `primero_rotate_keys`, remove the old key (design section 16.5) | None known. Tested in `test_retention.py` and `test_governance.py` |
| Callback signing secret | `primero_callback_config rotate <client>` | Takes effect at once; the receiver must accept the new secret at the same time |
| Primero integration credentials (user name, password, Bearer token, identity-provider client secret) | File form (`NAME_FILE`): write a new file and `mv` it over the old one. The worker re-reads within `PRIMERO_CREDENTIAL_REFRESH_SECONDS` (default 300) or at the next 401; no restart | A plain environment variable of a running process cannot be rotated: update it and restart `backend` and `primero_worker`. Revoke by emptying or removing the file: sending stops with `secret_unavailable` within the refresh interval or at the next 401 |
| Outbound credentials named by a destination | File form: replace the file; read on every request | Revocation is immediate |
| Identity-provider token (identity-provider mode) | Renewed automatically before expiry, and once more after a 401 (scenario SEC-01); discarded when the client secret changes | None known |
| Django `SECRET_KEY` | Replace the secret and restart | No `SECRET_KEY_FALLBACKS`: operators are signed out of the admin. No effect on queued data |
| `PRIMERO_UUID_NAMESPACE` | **Never rotated**, by design | It derives the Primero case IDs. Changing it would let a resubmission create a second case, so it is escrowed with the payload keys (design section 16.6) |
| Database role passwords | Deployment procedure (`deploy/db_roles.sql`), then replace the secret file | Manual; needs a restart |
| Alert webhook, metrics and e-mail secrets | Replace the secret and restart the service | Read at start |

There is no built-in vault client: a vault agent or the orchestrator writes the files that `NAME_FILE` points to (design section 12.5).

**Possible extension.** An overlap window for client keys and callback secrets (two active keys per
client for a set period) is a small change. It is not part of D3.

## 4. Inbound updates from Primero (#68)

Not built, and not to be built: outside the contract scope (BP-01). Adding it takes a change request.
The gateway reads only two statuses back from Primero (referral status and case open or closed,
design section 8.12). This is off by default and switched on per environment. No notes, rejection
reasons or other case content are ever read.

## 5. Lesotho evidence

The test access is a BITZ test account on the Lesotho CPIMS+ demo instance (Primero 2.16.0.2), with basic
authentication over HTTPS. The first successful call was on 1 December 2026. Between 1 and 22 December
2026 the gateway delivered 15 referrals to that system: each case was created, then referred to the chosen
service, and the CPIMS+ case number was read back. All had consent given; 8 were emergency referrals and
7 partial. The services were child protection, psychosocial support and formal education. The gateway also
delivered 13 updates there: 10 with extra information, 2 corrections and 1 completing a partial referral.
It read the referral status back (8 accepted, 5 in progress, 1 rejected). No Lesotho referral was held as
`needs_action`; 3 were held on the mock during development.

The production integration account is configured the same way (any supported authentication mode,
secrets from files). No code change is needed for it.

All 37 D3 scenarios pass against the mock (level 2). The Lesotho status of each scenario is in
[lesotho-results.yaml](evidence/lesotho-results.yaml). The remaining Lesotho scenarios are scheduled for
completion by 15 January 2027 with `scripts/replay_scenario.py`.

Five scenarios are proven without the Lesotho system by design. Four need a fault that cannot be
injected on a shared system, and SEC-06 is enforced on every file the project supplies:
- FAIL-03: timeout before the commit;
- FAIL-04: reply lost after the commit;
- DUP-02: two workers racing on one item;
- SEC-03: an invalid certificate.
- SEC-06: only the approved synthetic dataset (`test_synthetic_dataset.py`).

## 6. Behaviour worth knowing

- **Validation reports in two rounds.** Structural problems (a missing narrative, a wrong type) are
  reported first. Mapping problems (`unmapped_value`, `config_missing_target`) are reported only once
  the structure is valid. A referral with both kinds needs two corrections (scenario REF-02).
- **Categories without their own row.** They go in as "Other" through the approved `*` row, with the
  narrative note carrying the detail (#69). A table without a `*` row holds an unmapped code as
  `unmapped_value`; this is the case for sex codes.
- **Editing a CSV code table in the workbench.** The first edit of a CSV-backed table in the mapping
  workbench turns it into inline rows and keeps only rows that have a CPIMS+ value. Known-but-unmapped
  codes (a blank `primero_id`) then drop out of the draft and cannot be mapped there. Delivery is not
  affected: those codes are held either way. Until the inline format can hold unmapped rows, edit the
  Lesotho worksheets in `primero/config/lesotho/*.csv` and activate them with `primero_mapping`
  (README, "Changing the mapping").
- **Several destinations.** The circuit escalation alerts (`circuit_open:4h`, `:24h`) follow the
  default Primero destination. Extra generic destinations get their own `circuit_open` alert, but not
  the 4 h and 24 h escalations. This does not affect the single Lesotho destination.

## 7. Differences from the contract wording

Retry timing, audit coverage and the dashboard counts follow the contract wording: retries wait exactly
1, 5, 30 and 120 minutes unless `retry.jitter` is switched on (design section 10.4), the contract's audit
events are mapped in design section 8.9, and the status page has the headline counts of design section
12.4. They are not listed here.

- **Supporting-material indicator (#38, SCOPE-003).** The indicator is never sent (design section 8.4.8).
  The mapping files carry `flags.supporting_material_indicator: false`, and no rule writes the indicator.
- **Lookup IDs (#38, AC8).** The contract says the gateway queries CPIMS+ for lookup IDs. The gateway uses
  approved, versioned code tables and checks them against Primero's live configuration with the drift
  check, holding any operation that uses a drifted option. The reasons are in design section 8.4.7.
- **Audit events (#43).** Each attempt's outcome is audited (`delivered`, `attempt_failed`,
  `marked_unresolved`, `needs_action`), and the agent's initiation and confirmation are fields of the
  submission event. There is no separate `attempt_started` event: the name is defined but nothing writes it.
  Opening an operation or one audit event in the admin is audited (`admin_viewed`, `audit_viewed`); opening
  other list pages is not.
- **Gateway host monitoring (#44).** The watchdog (`primero_watchdog`) must run on a machine other than the
  gateway host, because a stopped gateway cannot alert about itself. Until it is scheduled there, a whole-host
  failure raises no alert (design section 14.5).
- **Login (#37).** The contract names a JWT from `POST /api/v2/tokens`. Native Primero 2.16 issues a
  session, not a token, so the gateway uses HTTP Basic, a session or an identity-provider token, chosen
  by configuration (design section 1.5). Lesotho uses Basic authentication over HTTPS. Secrets are read
  from the environment or from files (`NAME_FILE`), which the host's secret store fills.

## 8. Defects found and fixed during the D3 evidence work

Severity: **Critical** loses, duplicates or discloses a child's case; **High** delays or blocks
referrals for everyone; **Medium** refuses a valid request or gives a wrong error, with a workaround;
**Low** is a misleading message or wasted work with no effect on delivery. No defect rated Critical
was found. The same ratings, with the commit that fixed each defect, are in
[`evidence/defects.yaml`](evidence/defects.yaml) and the D3 test report.

| Defect | Severity | Effect before the fix | Fixed in |
|---|---|---|---|
| Unicode digits (such as `²`) passed the number checks on the feed `limit`, the `Content-Length` header and Primero's `Retry-After` | Medium: a server error instead of a clear refusal; no referral was lost or exposed | A 500 error instead of a 400, or a crash reading a Primero reply | `queries.py`, `api/middleware.py`, `client/http.py`, with tests |
| An identity-provider 429 or 5xx was treated as refused credentials | High: a short provider outage stopped all referrals although Primero was healthy | A short provider outage paused all sending for 30 minutes | `connectors/auth.py`, with tests |
| A referral without `consent.obtained_from` was refused | Medium: valid referrals were wrongly refused | Agents had to fill a field the consent rules do not need | `serializers.py`, `submission.py`, with tests |
| The generic REST connector's read-back named every sent field as not saved, not only the ones the destination dropped | Low: misleading detail, and the connector is not used by the Lesotho route | A misleading Needs Action detail | `connectors/rest.py`, with tests |
| A token living 60 seconds or less was renewed on every request in the Primero identity-provider mode | Low: extra load only | One extra token request per call | `connectors/auth.py`, with a test |
| REST schema uploads with a non-finite number or a YAML alias got the generic "valid JSON or YAML" message | Low: cosmetic | The specific reason was hidden from the operator | `connectors/rest_schema.py`, with tests |
