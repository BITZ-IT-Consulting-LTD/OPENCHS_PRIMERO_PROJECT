# Known gaps and limitations

What the D3 gateway does not do yet, what it does differently from what a reader might expect, and what
waits on someone else. Each item says what happens today, why, and what closes it. Status as of
22 December 2026. Open decisions owned by other parties are listed in design section 18.2; this page
is the delivery view of them.

## 1. Re-referral

**Today.** Not built. `update.type: re_referral` is refused with `422 update.type: not_supported`
(and `disabled` on the Lesotho mapping), and a second Create Referral for an OPENCHS case that already
has a live referral is refused with `409 case_already_referred` (the existing `referral_ref` is returned).
Scenario UPD-04 in the [test report](evidence/D3_TEST_REPORT.md) records this behaviour.

**Why.** A re-referral reuses the Primero case and creates a new referral on it. The rules are not
agreed: who may re-refer, whether the first referral must be closed or revoked first, and whether the
service may change (Ministry decision OD-03). The schema is ready for it (`parent_referral_id`, design
section 5.2), so no data migration will be needed.

**Meanwhile.** Send new information with `supplementary_information`. A referral to another service
is made in CPIMS+ by the caseworker.

**Closes when.** The Ministry agrees the OD-03 rules, then the executor and its tests are built (#40).

## 2. Record deletion

**Today.** The gateway never deletes anything in Primero, and the integration role should not be given
the right to. When consent is withdrawn (`POST /referrals/{ref}/consent`), everything still queued for
the referral is cancelled and later updates are refused, but a case already delivered stays in CPIMS+.
There is no OPENCHS endpoint to ask for a deletion.

Inside the gateway, data is deleted by design:
- the encrypted payload, once an operation is delivered or cancelled;
- operation metadata, status events and old audit events, after the retention period
  (`primero_purge`, design section 5.3);
- workbench samples, after one day.

The audit chain stays verifiable after a purge.

**Why.** Erasing a child-protection record is a Ministry case-management decision, not an integration
one. A delete sent automatically from the helpline could remove a record a caseworker is acting on.

**Closes when.** The Ministry defines the process for a withdrawal after delivery (who in CPIMS+ is
told, and whether the record is closed, restricted or erased). The gateway can then notify it, for
example as a case note or an alert to an operator. Deleting through the API stays out of scope unless
the Ministry asks for it.

## 3. Key and secret rotation

| Secret | Rotation today | Limitation |
|---|---|---|
| OPENCHS client key | `primero_client_key rotate <name>` issues a new key, audited | The old key stops working at once; there is no overlap window. OPENCHS must switch at the same moment. Requests refused in between can be resent with the same `Idempotency-Key`, so nothing is lost or duplicated |
| Payload encryption keys | Add the new key first in `PRIMERO_PAYLOAD_KEYS`, restart, `primero_rotate_keys`, remove the old key (design section 16.5) | None known. Tested in `test_retention.py` and `test_governance.py` |
| Callback signing secret | `primero_callback_config rotate <client>` | Takes effect at once; the receiver must accept the new secret at the same time |
| Primero integration password | Update the secret store, restart `backend` and `primero_worker` | Needs a restart; not reloaded while running |
| Identity-provider token (if Lesotho uses one) | Renewed automatically before expiry, and once more after a 401 (scenario SEC-01) | None known |
| Django `SECRET_KEY` | Replace and restart | No `SECRET_KEY_FALLBACKS`: operators are signed out of the admin. No effect on queued data |
| `PRIMERO_UUID_NAMESPACE` | **Never rotated**, by design | It derives the Primero case IDs. Changing it would let a resubmission create a second case, so it is escrowed with the payload keys (design section 16.6) |
| Database role passwords | Deployment procedure (`deploy/db_roles.sql`) | Manual; needs a restart |

**Closes when.** If the OPENCHS team needs zero-downtime key changes, an overlap window for client
keys and callback secrets is a small change (two active keys per client for a set period). It has not
been requested.

## 4. Inbound updates from Primero (#68)

Not built, and not to be built: outside the contract scope (BP-01). It needs a change request first.
The gateway reads only two statuses back from Primero (referral status and case open or closed,
design section 8.12). That is off until UNICEF approves it (OD-01). No notes, rejection reasons or
other case content are ever read.

## 5. Lesotho evidence (level 3) is not yet possible

All 35 D3 scenarios pass against the mock (level 2). None has been run against the Lesotho system as
evidence yet ([lesotho-results.yaml](evidence/lesotho-results.yaml)). The blockers:

| Needed | From | Issue |
|---|---|---|
| A dedicated integration account with the least-privilege role (design section 13). The demo has been reached only with personal caseworker accounts, which are not evidence for the integration role | Primero | #22, #37 |
| Ministry approval of the field mapping and code tables ([FIELD_MAPPING.md](FIELD_MAPPING.md): 0 rows approved) | Ministry | #38, #69 |
| A recipient user for each service (every service is inactive until then) | Ministry | #27, #70 |
| The ABR ID target field (a referral with an ABR ID is refused with `config_missing_target` until then) | Ministry | #25 |
| Reporter fields on the Lesotho case form | Ministry, Primero | #26 |
| Authentication mode, TLS chain and network allow-listing | Primero | #22 |

Four scenarios can only ever be simulated, because they need faults that cannot be caused safely on a
shared system:
- FAIL-03: timeout before the commit;
- FAIL-04: reply lost after the commit;
- DUP-02: two workers racing on one item;
- SEC-03: an invalid certificate.

Their Lesotho entries say so.

## 6. Behaviour worth knowing

- **Validation reports in two rounds.** Structural problems (a missing narrative, a wrong type) are
  reported first. Mapping problems (`unmapped_value`, `config_missing_target`) are reported only once
  the structure is valid. A referral with both kinds needs two corrections (scenario REF-02).
- **`complete_partial` does not check Primero first.** It sends the supplied mapped fields without
  reading whether they are still empty in CPIMS+, so a value a caseworker entered in the meantime is
  overwritten (design section 6.3).
- **Unknown categories.** With a `*` fallback row approved, an unmapped category goes in as "Other",
  with the narrative note carrying the detail. Without it, the referral is held as `unmapped_value`.
  Whether a fallback is acceptable is a Ministry decision (#69).
- **Some Needs Action codes are plain strings.** `reconcile_ambiguous`, `poison_operation` and
  `payload_unreadable` are stored outside the `NeedsActionCode` choices. They work and are shown, but
  adding them to the choices needs a migration (design section 10.3).
- **Several destinations.** The circuit escalation alerts (`circuit_open:4h`, `:24h`) follow the
  default Primero destination. Extra generic destinations get their own `circuit_open` alert, but not
  the 4 h and 24 h escalations. This does not affect the single Lesotho destination.

## 7. Defects found and fixed during the D3 evidence work

| Defect | Effect before the fix | Fixed in |
|---|---|---|
| Unicode digits (such as `²`) passed the number checks on the feed `limit`, the `Content-Length` header and Primero's `Retry-After` | A 500 error instead of a 400, or a crash reading a Primero reply | `queries.py`, `api/middleware.py`, `client/http.py`, with tests |
| An identity-provider 429 or 5xx was treated as refused credentials | A short provider outage paused all sending for 30 minutes | `connectors/auth.py`, with tests |
| A token living 60 seconds or less was renewed on every request in the Primero identity-provider mode | One extra token request per call | `connectors/auth.py`, with a test |
| REST schema uploads with a non-finite number or a YAML alias got the generic "valid JSON or YAML" message | The specific reason was hidden from the operator | `connectors/rest_schema.py`, with tests |
| The generic REST connector's read-back named every sent field as not saved, not only the ones the destination dropped | A misleading Needs Action detail (the connector is not used by the Lesotho route) | `connectors/rest.py`, with tests |
| A referral without `consent.obtained_from` was refused | Agents had to fill a field the consent rules do not need | `serializers.py`, `submission.py`, with tests |
