# Environments and versions

The environment matrix for the D3 gateway (#22, #63). Addresses, accounts and credentials are not
recorded here, because this repository is public. They are kept in the project's private records and
the per-environment secret store. Every non-production environment uses synthetic data only.

## Environments

| Environment | Purpose | Gateway | Primero side | Mapping | Data | Status | Secret store |
|---|---|---|---|---|---|---|---|
| Developer workstation | Build and unit/integration tests | Docker Compose with `docker-compose.override.yml` | Built-in mock Primero API v2 (`/mock-primero/api/v2`) | `mock.mapping.yaml` | Synthetic | In use | Plain variables in a local `.env` (never committed); placeholder values only |
| CI (GitHub Actions) | Lint, migration check, tests with coverage floor, dependency audit on every change under `apps/gateway/` | Python 3.12 on `ubuntu-latest`, PostgreSQL 16.15 service | Mock only | `mock.mapping.yaml` | Synthetic | In use (`.github/workflows/gateway.yml`) | Throwaway test values set by the workflow; no real secrets |
| Lesotho CPIMS+ demo (sandbox) | First calls against the real Lesotho configuration: field identifiers, option lists, services | Developer workstation, mock off | Lesotho demo instance, Primero 2.16.0.2 | Private test mapping kept outside the repository; production proposal in `lesotho.mapping.yaml` | Synthetic test cases, flagged as tests in the referral note | Reachable with personal caseworker accounts for the BITZ developers (S5 action 1). **Integration account not yet issued** (#22, #37) | Local `.env` outside Git, or `NAME_FILE` files, on the developer's machine |
| OPENCHS test environment | OPENCHS calling the gateway end to end | To be deployed | Mock, then the Lesotho test system | `mock.mapping.yaml`, then `lesotho.mapping.yaml` | Synthetic | Not set up yet; needs a host from the OPENCHS team (#63) | Docker secrets (`NAME_FILE`) from `docker-compose.prod.yml`, or the host's secret store |
| Joint UAT | OPENCHS, gateway and CPIMS+ test connected with the production roles | To be deployed (`docker-compose.prod.yml`) | Lesotho CPIMS+ test system | `lesotho.mapping.yaml`, Ministry-approved | Approved synthetic dataset (S-08) | Not set up yet; waits on the integration account and the approved mapping (#63) | Docker secrets (`NAME_FILE`), one file per secret in `deploy/secrets/`, mode 0400 or 0440 |
| Production | Live referrals | `docker-compose.prod.yml` behind nginx, production checks enforced | Lesotho CPIMS+ production | `lesotho.mapping.yaml`, Ministry-approved and activated with two-person approval | Real | Not started (after G4) | Docker secrets (`NAME_FILE`) or a vault agent or orchestrator that writes the files; rotatable and revocable without a restart for the Primero and outbound credentials |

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

Every environment has its own settings (from `.env.dev.example` or `.env.example`), its own client keys,
payload encryption keys and UUID namespace, and its own Primero account. Nothing is shared between
environments. The settings are described in design section 12.2 and in [SETUP_AND_SUPPORT.md](SETUP_AND_SUPPORT.md).
In production, `manage.py check` refuses to start with an unsafe setting (debug or mock on, a plain
`http://` Primero address, wildcard hosts, missing secrets).

## Secrets per environment

Each secret is supplied as `NAME` (the value) or `NAME_FILE` (the path of a file that holds it), never
both (design section 12.5). Outside a developer workstation, use the file form.

| Secret | Variable | Rotation without a restart |
|---|---|---|
| Django secret key | `SECRET_KEY_FILE` | No: replace the file and restart |
| Database password (service role) | `DB_PASSWORD_FILE` | No |
| Database password (migration role) | `DB_MIGRATE_PASSWORD_FILE` | No |
| Database password (purge role) | `DB_PASSWORD_FILE` of the `maintenance` service, from the secret `gateway_maint_db_password` | No |
| Primero user name and password | `PRIMERO_USERNAME_FILE`, `PRIMERO_PASSWORD_FILE` | Yes |
| Primero Bearer token or identity-provider client secret | `PRIMERO_BEARER_TOKEN_FILE`, `PRIMERO_IDP_CLIENT_SECRET_FILE` | Yes |
| Payload encryption keys | `PRIMERO_PAYLOAD_KEYS_FILE` | No: add the new key first, restart, run `primero_rotate_keys` |
| Case UUID namespace | `PRIMERO_UUID_NAMESPACE_FILE` | Never rotated |
| Alert webhook, metrics token, e-mail password, reference-set token | `PRIMERO_ALERT_WEBHOOK_SECRET_FILE`, `PRIMERO_METRICS_TOKEN_FILE`, `EMAIL_HOST_PASSWORD_FILE`, `OPENCHS_REFSET_TOKEN_FILE` | No |
| Outbound credentials named by a destination | `<NAME>_FILE` for each name | Yes, read on every request |

`docker-compose.prod.yml` mounts the files from `deploy/secrets/` (or `SECRETS_DIR`) at `/run/secrets/`
and sets the `_FILE` variables. The files are never committed. The values for each environment are kept
in that environment's secret store, not in this repository.
