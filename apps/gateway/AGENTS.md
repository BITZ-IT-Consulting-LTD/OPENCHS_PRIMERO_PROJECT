# Working on the gateway

Read `docs/SYSTEM_DESIGN.md` before changing code. It is the source of truth for the data model (section 5), the inbound API (6), the Primero client (7), components (8), processing and state machine (9), retries and outages (10), concurrency (11), configuration (12) and security (13). If an issue conflicts with the design, raise it on the issue; do not silently diverge.

## Rules

- **This repository is public.** No real child data, credentials, tokens, `.env` files or internal URLs in code, fixtures, tests, commits or issue comments. Use synthetic data only.
- **Never log case content.** Log operation IDs, statuses and error classes only.
- **Do not guess or fabricate values** for Primero fields. An unmapped or missing value is a `needs_action`, never a default.
- **No duplicate cases.** Every create uses the deterministic case UUID and goes through reconciliation on an uncertain outcome (sections 8.7, 10).
- Commits and pull requests carry no AI or tool attribution (no `Co-Authored-By` trailers, no "Generated with" lines).

## Workflow

- One branch per issue: `feat/<issue-number>-<short-name>`. Open a pull request that references the issue (`Closes #<n>`).
- Run before pushing:
  ```bash
  docker compose exec backend ruff check . && docker compose exec backend ruff format --check .
  docker compose exec backend python manage.py makemigrations --check --dry-run
  docker compose exec backend pytest -q
  ```
- New models need migrations in the same pull request.
- Tests use the mock Primero API (`primero/mock_primero/`), never a real Primero instance.

## Code structure

- Layering (section 4.2): API views → `services/` → domain and `worker/` → `client/`. The Primero client takes and returns plain data classes and knows nothing about Django models.
- Settings are read from `django.conf.settings.PRIMERO`; add new variables to `gateway/settings.py`, `.env.example` and section 12 of the design together.
- Keep modules small and typed. Follow the module layout in section 4.3.
