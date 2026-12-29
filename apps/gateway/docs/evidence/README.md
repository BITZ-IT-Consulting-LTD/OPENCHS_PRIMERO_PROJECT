# D3 test evidence

Test data and results for each scenario in the D3 evidence request (the security results are summarised for the Ministry in [SECURITY_TEST_REPORT.md](../SECURITY_TEST_REPORT.md)): referrals, consent, ABR ID,
mapping, updates, failures, duplicates and security. All data here is synthetic. No real child, case,
address or credential appears in any file.

| File | What it is |
|---|---|
| [scenarios.yaml](scenarios.yaml) | The catalogue: each scenario's ID, title, input files, the issues and criteria it covers, its test, and the existing tests that support it |
| [test-data/](test-data/) | The input of each scenario: a full request body, named `<scenario>_<case>.json` (`.update.json` and `.consent.json` for the other endpoints) |
| [D3_TEST_REPORT.md](D3_TEST_REPORT.md) | The generated report: run date, code version, environment, and for each scenario the input, steps, expected and actual result |
| [defects.yaml](defects.yaml) | The defects found while producing the evidence: severity with its reason, the test that found each, the fix and the status. Rendered in the report |
| [SYNTHETIC_DATASET.md](SYNTHETIC_DATASET.md) | The rules of the approved synthetic dataset (S-08), checked on every test run |
| [lesotho-results.yaml](lesotho-results.yaml) | The status of each scenario on the Lesotho system (level 3): run, not run with the reason, or simulated only with the reason |
| `../../primero/tests/test_d3_scenarios.py` | One end-to-end test per scenario, marked `@pytest.mark.scenario("<ID>")`. Its docstring holds the steps and the expected result printed in the report |

## Evidence levels

| Level | Where | Status |
|---|---|---|
| 2: simulated integration | The gateway against its mock Primero API v2, in the test suite and in CI | All 37 scenarios |
| 3: Lesotho | The gateway against the Lesotho CPIMS+ test system | 15 referrals and 13 updates delivered, 1 to 22 December 2026; remaining scenarios scheduled by 15 January 2027 ([KNOWN_GAPS.md](../KNOWN_GAPS.md) section 5) |

## Regenerate the report

Inside the gateway container (it needs the test database), after committing:

```bash
docker compose exec backend python scripts/evidence_report.py --code-version "$(git rev-parse --short HEAD)" --tester "Automated test suite (pytest)"
```

`--tester` names who ran the tests and is printed on every scenario; without it the report says
"Automated test suite (pytest)". The report also lists the defects from `defects.yaml`.

The script runs every scenario test and its supporting tests, then rewrites `D3_TEST_REPORT.md`. Never
edit the report by hand. A failing test appears as **Failed**, with the failure in the report, and a
scenario with no passing test as **Not tested**. Nothing is left out.

To run the scenarios without writing a report:

```bash
docker compose exec backend pytest -q primero/tests/test_d3_scenarios.py
docker compose exec backend pytest -q -m scenario -k fail_      # one group (ref_, con_, abr_, map_, upd_, fail_, dup_, sec_)
```

## Repeat a scenario on the Lesotho system

Use the configured integration account (on the test system, the BITZ test account), the activated
Lesotho mapping and synthetic data only. Point a gateway
configured for Lesotho at the test system, then send the scenario's input file:

```bash
export GATEWAY_URL=https://<gateway> GATEWAY_KEY=<client key from the secret store>
scripts/replay_scenario.py validate docs/evidence/test-data/REF-01_complete.json     # checks only, sends nothing
scripts/replay_scenario.py create   docs/evidence/test-data/REF-01_complete.json
scripts/replay_scenario.py update   <referral_ref> docs/evidence/test-data/UPD-01_extra_information.update.json
scripts/replay_scenario.py consent  <referral_ref> docs/evidence/test-data/CON-03_withdraw_after_referral.consent.json
```

Each create gets a run suffix on the referral and case IDs, so a scenario can be repeated without being
refused as a duplicate. The script prints HTTP statuses, operation statuses, field paths, codes and the
CPIMS+ display ID, never case content.

For each run, record in `lesotho-results.yaml`:
- the status (`passed` or `failed`);
- the date;
- the code version;
- the operation ID;
- the CPIMS+ display ID;
- what was seen in CPIMS+.

Screenshots of CPIMS+ belong in the project's private evidence folder, not in this repository: they
show account names and the instance address.

Four scenarios are proven on the mock by design, because their faults cannot be injected on a shared
system:
- FAIL-03: timeout before the commit;
- FAIL-04: reply lost after the commit;
- DUP-02: two workers racing on one item;
- SEC-03: an invalid certificate.

`lesotho-results.yaml` gives the reason for each.
