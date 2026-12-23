# Security test report: OPENCHS to Primero CPIMS+ gateway

For review by the Ministry security authority (#46). It lists each security requirement, the scenarios
and tests that prove it, the result on the mock, and the status on the Lesotho test system with the
reason where it has not been run. Every result below can be repeated: the scenario IDs are those of
the [D3 test report](evidence/D3_TEST_REPORT.md), whose generated rows give the run date, code version
and the steps, expected and actual result of each. The controls themselves are described in
[GATEWAY_SECURITY_REVIEW.md](GATEWAY_SECURITY_REVIEW.md) and section 13 of
[SYSTEM_DESIGN.md](SYSTEM_DESIGN.md).

## 1. Scope

In scope: the gateway's inbound API for OPENCHS, its connection to Primero, the secrets it holds, its
logs and audit record, and the test data. Out of scope: Primero itself, the OPENCHS system, the hosting
network and firewall, and the Ministry's own access policies. Network controls (for example the
address allow list in front of the gateway) are confirmed by the people who run each environment, not
by these tests.

## 2. Method

| Level | What it is | Used for |
|---|---|---|
| 2: simulated integration | The gateway against its in-process mock Primero API, in the automated test suite and in CI. Faults (timeouts, refusals, expired logins, bad certificates) are injected on purpose | Every requirement below |
| 3: Lesotho | The gateway against the Lesotho CPIMS+ test system with the dedicated integration account and the approved mapping | Not run yet |

Each scenario is one end-to-end test that sends a synthetic request through the real API, lets the
real worker deliver it, and checks what the mock holds. All data is synthetic
([SYNTHETIC_DATASET.md](evidence/SYNTHETIC_DATASET.md)). Level 2 proves the gateway's behaviour. It
does not prove Lesotho's configuration: that is level 3.

Why level 3 has not been run: the dedicated, least-privilege integration account has not been issued,
and the Lesotho mapping has not been approved by the Ministry. Earlier calls to the Lesotho test
system used a personal caseworker login, which is not evidence for the integration account.
Four scenarios (FAIL-03, FAIL-04, DUP-02 and SEC-03) cannot be caused safely on a shared system and
stay simulated only, with the reason in [lesotho-results.yaml](evidence/lesotho-results.yaml).

## 3. Results by requirement

Requirement texts are those of the D1 detailed requirements matrix (Annex D security tests).

| Requirement | What it asks | Scenarios | Mock (level 2) | Lesotho (level 3) |
|---|---|---|---|---|
| S-01 | Token issue, expiry, renewal: uninterrupted delivery, no credential in logs | SEC-01 | Passed | Not run: needs the integration account |
| S-02 | The integration account cannot set an unapproved field or read or administer beyond its need | SEC-02, SEC-04 | Passed | Not run: needs the integration account and its role |
| S-03 | Log inspection: no tokens, full narratives or ABR values; reporter anonymity intact | SEC-05, REF-05 | Passed | Not run: needs a run on Lesotho to inspect |
| S-05 | TLS 1.2 or newer and certificate verification; invalid certificates rejected | SEC-03 | Passed | Simulated only: see below |
| S-06 | Consent fields and override behave as approved; no unapproved disclosure | CON-01, CON-02, CON-03, CON-04, MAP-05 | Passed | Not run: needs the approved mapping and the Ministry's decision on the consent matrix |
| S-08 | Only approved synthetic data in test environments | SEC-06 | Passed | Not run: needs the Ministry's approval of the dataset |

S-04 and S-07 (the return-update channel) are future work under a contract addendum and are not part
of this report.

### S-01: login and renewal

| Evidence | Where |
|---|---|
| SEC-01: the mock expires the login after two calls; the gateway logs in again once and completes the delivery, one case, no loop | `primero/tests/test_d3_scenarios.py::test_sec_01_expired_login_is_renewed_once_while_sending` |
| A session login is renewed once when it expires | `primero/tests/test_client.py::test_session_mode_relogs_in_once_when_the_session_expires` |
| An identity-provider token is fetched, and fetched again once on a 401 | `primero/tests/test_client.py::test_idp_mode_fetches_a_bearer_token_and_refetches_once_on_401` |
| A refused login is never retried in a loop | `primero/tests/test_client.py::test_unauthorized_always_raises_auth_error` |
| A short-lived token is renewed at half its life, not on every request | `primero/tests/test_auth_modes.py::test_a_short_lived_token_is_renewed_at_half_its_life_not_on_every_request` |
| A provider outage does not pause sending as if credentials were refused | `primero/tests/test_auth_modes.py::test_provider_outage_is_transient_and_does_not_pause` |

The matrix asks that the real token lifetime and renewal be verified in the deployed contract rather
than assumed. That is a level 3 check. Native Primero 2.16 does not issue a JWT, so the gateway
supports Basic authentication, a session, or an identity-provider token by configuration
([KNOWN_GAPS.md](KNOWN_GAPS.md)).

### S-02 and unauthorised access

| Evidence | Where |
|---|---|
| SEC-02: the mock refuses the integration account with 403; the operation needs action, is not retried, nothing is created | `test_d3_scenarios.py::test_sec_02_limited_account_refusal_needs_action_and_is_not_retried` |
| A case outside the role's scope is 403 and a missing case 404 | `primero/tests/test_mock_primero.py::test_case_outside_the_role_scope_is_403_and_a_missing_case_is_404` |
| A field the account may not write is not silently accepted as saved | `primero/tests/test_client.py::test_unwritable_field_is_silently_dropped`, `primero/tests/test_fields_not_saved.py` |
| SEC-04: missing, wrong, revoked and inactive keys get nothing; another client's referral is a 404; staff outside the operator group are refused | `test_d3_scenarios.py::test_sec_04_unauthorised_callers_get_nothing`, `primero/tests/test_api_security.py`, `primero/tests/test_admin.py` |
| Repeated failed authentication from one source is throttled and audited | `primero/tests/test_auth_failure_audit.py`, `primero/tests/test_throttling.py` |
| Admin sign-in lockout | `primero/tests/test_admin_lockout.py` |

What Primero lets the integration account do is set by Primero's role, not by the gateway. Whether the
role Lesotho issues is limited as asked is confirmed only at level 3.

### S-03: logs without child details

| Evidence | Where |
|---|---|
| SEC-05: with every log record captured at DEBUG, a delivery and an update leave no child name, narrative, phone number, ABR ID or client key in a log line or an audit event; the audit chain verifies | `test_d3_scenarios.py::test_sec_05_logs_and_audit_hold_no_child_details` |
| Redaction removes secrets and content from audit data | `primero/tests/test_audit.py::test_redaction_removes_secrets_and_content` |
| Secrets in log messages and extra fields are masked | `primero/tests/test_observability_logging.py::test_secrets_in_messages_and_extras_are_masked` |
| Alerts carry no case content | `primero/tests/test_alerts.py::test_no_case_content_in_messages` |
| REF-05: an anonymous reporter's details never leave the gateway | `test_d3_scenarios.py::test_ref_05_anonymous_reporter_details_never_leave_the_gateway` |
| API errors name the field path and a code, never the submitted value | `primero/tests/test_api_security.py`, `primero/tests/test_input_limits.py` |

Approved retention and restricted log access are Ministry decisions that are still open; the gateway's
retention purge and key rotation are tested in `primero/tests/test_retention.py`.

### S-05: transport security

SEC-03 starts local HTTPS servers, one with a certificate no trusted authority signed and one that
speaks only TLS older than 1.2, and checks that the gateway's transport refuses both and sends
nothing (`test_d3_scenarios.py::test_sec_03_untrusted_certificate_and_old_tls_are_refused`).
`primero/tests/test_configured_auth.py::test_rest_and_primero_deliver_client_certificate_over_verified_tls`
shows that verified TLS is kept when a client certificate is used. The transport requires TLS 1.2 or
newer, starts with no trusted authorities beyond the configured bundle, and disables redirects
([GATEWAY_SECURITY_REVIEW.md](GATEWAY_SECURITY_REVIEW.md)). The production checks refuse a Primero address that is
not HTTPS, debug mode, the mock, insecure cookies and missing HSTS
(`primero/tests/test_production_checks.py`).

On Lesotho this stays simulated only: the test system presents a valid public certificate, so an
invalid one cannot be shown there. The TLS version Lesotho negotiates is recorded with the first call
by the integration account.

### S-06: consent and disclosure

| Scenario | What is shown |
|---|---|
| CON-01 | Consent given: sent and recorded |
| CON-02 | Consent declined: refused unless a supervisor-authorised vital-interests basis is recorded |
| CON-03 | Consent withdrawn: the referral is blocked, queued updates are cancelled, later updates are refused, and delivered data is not deleted |
| CON-04 | Consent not obtainable: refused unless a supervisor-authorised basis is recorded |
| MAP-05 | A value with no approved mapping is never sent, and never guessed |
| MAP-06 | The supporting-material indicator is never sent |

The consent matrix itself is the Ministry's decision. These tests prove the gateway enforces the
matrix it is configured with; they do not approve it.

### S-08: synthetic data only

SEC-06 checks every request file in `docs/evidence/test-data/` and `docs/examples/` against the rules in
[SYNTHETIC_DATASET.md](evidence/SYNTHETIC_DATASET.md) on every test run, and shows that the rules
refuse a real-looking name, phone number, address, identifier or narrative. The Ministry's approval of
the dataset is not yet recorded.

## 4. Other security controls

| Control | Evidence |
|---|---|
| Secrets from `NAME` or `NAME_FILE` (container and vault-agent secret files), conflicts and unreadable files reported without the value, nothing secret in logs or `repr` | `primero/tests/test_secret_files.py` |
| Rotation without a restart: a changed credential is picked up, a revoked one is never used again, an unchanged refused one pauses instead of looping, cached tokens are dropped when the secret changes | `primero/tests/test_credential_rotation.py` |
| Client keys are checked against a stored hash and revocable; key fingerprints do not contain the key | `primero/tests/test_api_security.py::test_revoked_and_rotated_keys_stop_working`, `primero/tests/test_key_fingerprints.py` |
| Case payloads are encrypted at rest and deleted after delivery | `primero/tests/test_referral_api.py::test_payload_is_encrypted_at_rest`, REF-01 |
| Audit log: each step is recorded, the record is append-only and hash-chained, and opening it is itself audited | `primero/tests/test_audit_coverage.py`, `primero/tests/test_audit_append_only.py`, `primero/tests/test_audit.py` |
| Outbound controls: approved hosts only, no redirects, private addresses refused, callbacks signed | `primero/tests/test_outbound_policy.py`, `primero/tests/test_callbacks.py` |
| Input limits: body size, nesting depth, chunked bodies, malformed digits | `primero/tests/test_input_limits.py` |
| Dependency audit: `pip-audit -r requirements/base.txt` runs in the gateway CI workflow on every change, with pinned versions | `.github/workflows/gateway.yml` |
| Static checks: ruff lint and format, migrations check, `manage.py check`, and a coverage floor | `.github/workflows/gateway.yml` |

## 5. Not tested and limitations

- **Lesotho (level 3).** None of the requirements above has been run on the Lesotho system yet, for the
  reasons in section 2. The mock results do not show how Lesotho's roles, token lifetime or TLS
  configuration behave.
- **Primero's acceptance of the design.** Primero's written acceptance of the integration design is not
  recorded.
- **Penetration testing.** No external penetration test or load test has been run. The throttling and
  input-limit tests check behaviour, not resistance to a determined attacker.
- **Host and network.** Operating-system hardening, firewall rules, backups, disk encryption and the
  address allow list in front of the gateway belong to the host and are confirmed per environment.
- **Dependencies.** `pip-audit` reports known vulnerabilities in pinned Python packages at the time it
  runs. It does not cover the base container image or the host.
- **Retention and log access.** The retention period and who may read logs are Ministry decisions that
  are open.
- **Key rotation.** What rotates today and what does not, for each secret, is in section 3 of
  [KNOWN_GAPS.md](KNOWN_GAPS.md).
- **Record deletion.** The gateway does not delete records already delivered to Primero
  ([KNOWN_GAPS.md](KNOWN_GAPS.md)).
- **Defects.** Six defects were found and fixed while producing the evidence; they are listed with their
  severity in the Defects section of the [D3 test report](evidence/D3_TEST_REPORT.md).

## 6. Sign-off

| Requirement | Reviewed | Accepted | Comment |
|---|---|---|---|
| S-01 login renewal | | | |
| S-02 limited account permissions | | | |
| S-03 logs without child details | | | |
| S-05 transport security | | | |
| S-06 consent and disclosure | | | |
| S-08 synthetic data only | | | |
| Secrets handling and rotation | | | |
| Audit log protection | | | |
| Unauthorised access | | | |
| Dependency audit | | | |

| Ministry security authority | Name | Signature | Date |
|---|---|---|---|
| | | | |
