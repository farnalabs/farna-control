# SCIM front-door end-to-end test (FAR-3237)

`test_scim_frontdoor_e2e.py` proves the shipped SCIM reverse-proxy front door
end-to-end over HTTP. It is the behavioural counterpart of the static
`scripts/check_scim_frontdoor_parity.py` gate.

## What it boots

From the repository root, using a unique compose project name, a unique backend
image tag and an ephemeral loopback port:

- the shipped root `docker-compose.yml` — Postgres 16, Redis 8 and the backend
  image built from `backend/Dockerfile`;
- `backend/tests/e2e/scim_frontdoor/docker-compose.scim-e2e.yml` — enables SCIM
  for a seeded target organisation with a strong bearer token and a throwaway
  team licence, runs the real Alembic chain, and starts the shipped
  `deploy/nginx/default.conf` verbatim in `nginx:alpine` with a fixture SPA
  shell. A temporary runtime override resets the base stack's fixed host ports
  so concurrent stacks cannot collide.

Teardown (`docker compose down -v --remove-orphans` plus removal of the unique
image tag) always runs in a `finally`.

## Assertions (all through the published front-door port)

- unauthenticated `GET /scim/v2/Users` is a SCIM `401` error document
  (`application/scim+json`), not the SPA and not `200`;
- authenticated `GET /scim/v2/Users` is a `200` SCIM `ListResponse` containing
  the seeded admin account;
- `/` and an unknown client route still return the SPA HTML shell; bare `/scim`
  redirects into `/scim/` with a relative `Location` that resolves on the
  published origin and port (the redirected request is never the SPA, and the
  resolved target origin serves the unauthenticated SCIM `401` envelope);
  `GET /scim/v2/does-not-exist` is the SCIM `404 noTarget` envelope, not HTML;
- an oversized SCIM request is rejected by the proxy body-size cap (`413`);
- the API SCIM rate limit returns the SCIM `429 tooMany` envelope with a
  `Retry-After` header.

## Run locally

Docker must be running. From the repository root:

```bash
cd backend
uv sync --frozen
uv run --no-build --no-sync pytest tests/e2e/scim_frontdoor -m e2e -q --tb=short --timeout=1800 -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings
```

Or from the repository root:

```bash
uv run --project backend pytest backend/tests/e2e/scim_frontdoor -m e2e -q --tb=short --timeout=1800
```

When Docker is unavailable locally the test skips with the reason; when `CI` is
set it fails instead, because the dedicated `scim-frontdoor-e2e` job is the only
gate that executes this proof.

## CI

`.github/workflows/ci.yml` job `scim-frontdoor-e2e` (`SCIM front door
end-to-end`) runs this suite on `ubicloud-standard-2`. It is path-gated at step
level on the SCIM surface, the shipped front-door configs, the backend image and
this harness; non-PR events run it unconditionally.
