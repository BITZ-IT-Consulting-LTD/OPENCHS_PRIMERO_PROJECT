# The approved synthetic dataset

Requirement S-08 says that only approved synthetic data is used in test environments. This document
defines that dataset: what a synthetic record may contain, and how the build refuses anything else.

**Version 1.0, 29 December 2026. Approved for every test environment.**

The dataset is every JSON request body in two folders:

| Folder | What it holds |
|---|---|
| [test-data/](test-data/) | The input of each scenario in the [test report](D3_TEST_REPORT.md) |
| [../examples/](../examples/) | The sample requests used in the guides and by the sample command |

The rules are code, in `primero/tests/synthetic_rules.py`. `primero/tests/test_synthetic_dataset.py`
checks every file against them on each test run, and scenario SEC-06 reports the result. A file that
breaks a rule fails the build, and the failure names the field path and the rule, never the value.

## Rules

| Rule | Applies to | What is allowed |
|---|---|---|
| R1 | Every field | Only fields on the approved list. A new field is refused until its rule is written here and in the code |
| R2 | Person names (`contact_fullname`) | Only the reserved words `Test`, `Child`, `Example`, `Sample`, `Demo`, `Synthetic`, `Training` |
| R3 | Phone numbers (`reporter_phone`) | Ten digits starting with six zeros, a block no operator assigns (for example `0000000000`) |
| R4 | Staff identifiers (`initiated_by`, `recorded_by`, `supervisor_authorised_by`) | `agent.testNN`, `supervisor.testNN`, `operator.testNN` (two digits) or `training-agent`; blank where the field is optional |
| R5 | Case and referral identifiers | Start with `SYN-` or `TRAINING-`; or, in the examples only, a case ID from `900000` to `900099` and a referral ID `R-000NNN` |
| R6 | ABR ID (`abr_id`) | Blank; or a reserved value (first six digits `123456` or `012345`, then `1` or `2`, then `0000` and one digit); or at most five digits, which is invalid on purpose |
| R7 | Free text (`narrative`, `reason`, `subject`) | Says it is synthetic, holds no digits, at most 200 characters |
| R8 | Places (`contact_location_id_2`) | A district or council code of the form `LS-XX-NN`. No street, village, plot or coordinates |
| R9 | Age and dates | An age from 0 to 17, never a date of birth. Timestamps are the time of the test: epoch seconds from 2000-01-01, or ISO 8601 with its offset |
| R10 | Codes, flags and consent values | Letters, digits, underscore or hyphen only; true or false for flags |
| R11 | Anywhere, also in the raw file text | No e-mail address, web address, host name or IP address |

The test also keeps the folders in step: every file in `test-data/` is named after a scenario and used
by one, so no input sits unreferenced.

## Where the rules come from

Each rule describes what the files already did, then makes it binding. The names are a fixed, obviously
fake vocabulary. The phone and ABR ranges are blocks that are not in use. Identifiers carry a visible
prefix, so a synthetic record can never be mistaken for a real one in a case list or a log. Free text is
labelled and has no digits, so it cannot carry a number, a date or an address. Places are codes, so the
data cannot hold an address finer than a district or council.

## What the check proves and does not prove

- It proves that no file in the two folders contains a value outside these rules, and that the rules
  refuse real-looking names, phone numbers, addresses, identifiers, narratives and contact channels
  (the test feeds each kind to the rules and expects a refusal).
- It does not prove that nobody loads other data into a test environment by hand. That is a procedure for
  the people who run each environment: use only the files above, or records created from the
  Lesotho mapping's own demonstration data, and never copy a real record in.
- Using real data in a test environment is outside this dataset. It needs the Ministry's separate written
  approval and safeguards, and a dataset rule would have to be added first.

## Approval

Version 1.0 of this dataset (29 December 2026) is the approved synthetic dataset for every test
environment. The project team maintains the rules and the tests enforce them. A change to a rule makes a
new version.

| Name | Role | Date | Signature |
|---|---|---|---|
| | | | |
