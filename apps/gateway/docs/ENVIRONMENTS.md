# Environments and versions

The environment matrix for the D3 gateway (#22, #63). Addresses, accounts and credentials are not
recorded here, because this repository is public. They are kept in the project's private records and
the per-environment secret store. Every non-production environment uses synthetic data only.

Status as of 22 December 2026.

## Environments

| Environment | Purpose | Gateway | Primero side | Mapping | Data | Status |
|---|---|---|---|---|---|---|
| Developer workstation | Build and unit/integration tests | Docker Compose with `docker-compose.override.yml` | Built-in mock Primero API v2 (`/mock-primero/api/v2`) | `mock.mapping.yaml` | Synthetic | In use |
| CI (GitHub Actions) | Lint, migration check, tests with coverage floor, dependency audit on every change under `apps/gateway/` | Python 3.12 on `ubuntu-latest`, PostgreSQL 16.15 service | Mock only | `mock.mapping.yaml` | Synthetic | In use (`.github/workflows/gateway.yml`) |
| Lesotho CPIMS+ demo (sandbox) | First calls against the real Lesotho configuration: field identifiers, option lists, services | Developer workstation, mock off | Lesotho demo instance, Primero 2.16.0.2 | Private test mapping kept outside the repository; production proposal in `lesotho.mapping.yaml` | Synthetic test cases, flagged as tests in the referral note | Reachable with personal caseworker accounts for the BITZ developers (S5 action 1). **Integration account not yet issued** (#22, #37) |
| OPENCHS test environment | OPENCHS calling the gateway end to end | To be deployed | Mock, then the Lesotho test system | `mock.mapping.yaml`, then `lesotho.mapping.yaml` | Synthetic | Not set up yet; needs a host from the OPENCHS team (#63) |
| Joint UAT | OPENCHS, gateway and CPIMS+ test connected with the production roles | To be deployed (`docker-compose.prod.yml`) | Lesotho CPIMS+ test system | `lesotho.mapping.yaml`, Ministry-approved | Approved synthetic dataset (S-08) | Not set up yet; waits on the integration account and the approved mapping (#63) |
| Production | Live referrals | `docker-compose.prod.yml` behind nginx, production checks enforced | Lesotho CPIMS+ production | `lesotho.mapping.yaml`, Ministry-approved and activated with two-person approval | Real | Not started (after G4) |

The Primero global demo system was used for early tests only. Results from it are preliminary and are
not Lesotho evidence (#63).

## Versions

| Component | Version | Where it is set |
|---|---|---|
| Python | 3.12.16 | `Dockerfile` (`python:3.12.16-slim`) |
| Django / Django REST framework | 5.2.19 / 3.18.3 | `requirements/base.txt` |
| gunicorn | 23.0.0 | `requirements/base.txt` |
| PostgreSQL | 16.15 | `docker-compose.yml`, CI service |
| Redis | 7.4.12 | `docker-compose.yml` |
| nginx (production) | 1.27 | `docker-compose.prod.yml` |
| Primero API | v2; Lesotho demo reports 2.16.0.2 | Read from the instance with `primero_discover` |
| Mock mapping | `mock-1.0.0` | `primero/config/mock.mapping.yaml` |
| Lesotho mapping | `lesotho-0.2.0` (proposal, not approved) | `primero/config/lesotho.mapping.yaml` |
| Gateway code | The Git commit; each test report records the commit it ran on | `docs/evidence/D3_TEST_REPORT.md` |

Dependabot proposes updates to the pinned Python packages, Docker images and GitHub Actions
(`.github/dependabot.yml`).

## Per-environment settings

Every environment has its own `.env` (from `.env.dev.example` or `.env.example`), its own client keys,
payload encryption keys and UUID namespace, and its own Primero account. Nothing is shared between
environments. The settings are described in design section 12.2 and in [SETUP_AND_SUPPORT.md](SETUP_AND_SUPPORT.md).
In production, `manage.py check` refuses to start with an unsafe setting (debug or mock on, a plain
`http://` Primero address, wildcard hosts, missing secrets).
