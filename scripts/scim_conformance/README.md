# SCIM conformance record/replay harness

Standalone CLI that drives a live SCIM 2.0 server with a bearer token, records
each exchange into a redacted JSON fixture, and replays the recorded requests
against a live server. It is part of the acceptance contract in
[`docs/scim/acceptance-contract.md`](../../docs/scim/acceptance-contract.md)
(FAR-3218).

The record/replay capture CLI is deliberately **not** a pytest module and must
never auto-collect. The separate CI runner is `gate.py` (see
[Conformance gate](#conformance-gate-far-3553) below); it is a CLI too, never a
collected test.

## Requirements

Python 3.12. The capture/replay harness is standard library only: no project
dependencies, no network unless you run it. `gate.py` imports
`scim2-tester==0.6.6`, `scim2-client==0.14.1` (with the `httpx2` extra) and
`scim2-models==0.12.7`; CI supplies them with `uv run --with` and they are not
backend lockfile dependencies.

## Run it

From the repository root:

```bash
python3 scripts/scim_conformance scenarios
python3 scripts/scim_conformance capture --help
```

Or from `scripts/`:

```bash
python3 -m scim_conformance scenarios
```

### Capture

```bash
python3 scripts/scim_conformance capture \
  --base-url https://control.example.test \
  --token-env FARNA_CONTROL_SCIM_TOKEN \
  --scenario okta-full-cycle \
  --tenant okta-dev \
  --build-sha "$(git rev-parse HEAD)" \
  --out docs/scim/evidence/2026-12-12-okta/okta-full-cycle.json
```

Built-in scenarios:

| Name | What it records |
|---|---|
| `discovery` | `ServiceProviderConfig`, `Schemas`, `ResourceTypes` |
| `okta-full-cycle` | Okta-shaped user and group lifecycle, filters and PATCH bodies |
| `entra-full-cycle` | Entra-shaped discovery, test connection, filters and PATCH bodies |

A custom sequence can be recorded from a JSON request list:

```json
[
  {"name": "users.list", "method": "GET", "path": "/scim/v2/Users", "query": {"filter": "userName eq \"a@example.test\""}},
  {"name": "users.create", "method": "POST", "path": "/scim/v2/Users", "body": {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "a@example.test", "externalId": "a-1"}}
]
```

```bash
python3 scripts/scim_conformance capture --base-url "$BASE_URL" --requests requests.json --out fixture.json
```

The token is read from `--token` when supplied, otherwise from the variable
named by `--token-env` (default `FARNA_CONTROL_SCIM_TOKEN`). Prefer the
environment form so it never lands in shell history.

### Replay

```bash
python3 scripts/scim_conformance replay \
  --base-url "$BASE_URL" \
  --token-env FARNA_CONTROL_SCIM_TOKEN \
  --fixture docs/scim/evidence/2026-12-12-entra/discovery.json \
  --assert-status \
  --report docs/scim/evidence/2026-12-12-entra/replay-report.json
```

Replay re-issues the recorded method, path, query and body, with the current
token. It compares the replayed status against the recorded status. Without
`--assert-status` it reports differences and exits 0; with it, any difference
exits 1.

Replay remaps resource ids. Each successful replayed `POST` create returns a
server-assigned `id` that usually differs from the id captured at record time,
so the harness rewrites that recorded id in every later id-scoped path, query and
request body (`GET`/`PATCH`/`DELETE`, group member values, filter expressions).
A full write cycle therefore replays against a fresh install (the create returns
a new id) or the capture install (the original resource was deleted during
cleanup).

## Recordings from a logging relay

Real IdP traffic can also be recorded by a relay placed in front of an install,
as JSON Lines with one `{recorded_at, name, request, response}` object per line.
Turn it into an anonymised fixture, one file per deployed build:

```bash
python3 scripts/scim_conformance import-relay \
  --input /path/outside/the/repo/okta.jsonl \
  --out docs/scim/evidence/2026-12-27-okta/okta-users-groups.json \
  --scenario okta-users-groups --tenant okta-dev --build-sha <sha> \
  --since 2026-12-27T18:00:00+00:00 --until 2026-12-27T20:00:00+00:00
```

Never commit the raw recording: this repository is public. The importer keeps
only the headers in `relay_import.py`'s allow-lists, replaces email domains, URL
origins and ids with stable placeholders, and refuses to write if it still finds
something identifying. It does not recognise people's names or IPv6 addresses, so
`backend/tests/unit/scripts/test_scim_relay_import.py` fails on a name,
`externalId` or email local part that is not a known test value: check it before
allowing it.

When a later fix changes what a recorded request should answer, keep the
recording and pass `--current-expectation "NAME=STATUS=REASON"`.

`backend/tests/unit/scim/test_scim_recorded_idp_replay.py` replays every
`docs/scim/evidence/*-okta/*.json` and `*-entra/*.json` fixture in recorded
order, so a new fixture needs no test change.

## Fixture format (`scim-conformance/fixture/v1`)

```json
{
  "schema": "scim-conformance/fixture/v1",
  "provenance": {
    "scenario": "okta-full-cycle",
    "tool_version": "1.0.0",
    "recorded_at": "2026-12-12T00:00:00Z",
    "base_url": "https://control.example.test",
    "build_sha": "<sha>",
    "tenant": "okta-dev"
  },
  "transactions": [
    {
      "name": "users.create",
      "request": {
        "method": "POST",
        "path": "/scim/v2/Users",
        "query": "",
        "headers": {"Accept": "application/scim+json", "Content-Type": "application/scim+json", "Authorization": "[REDACTED]"},
        "body": "{\"schemas\": [...], \"userName\": \"...\"}"
      },
      "response": {
        "status": 201,
        "headers": {"content-type": "application/scim+json"},
        "body": "{\"id\": \"...\"}"
      }
    }
  ]
}
```

An imported recording also carries `recorded_at` on each transaction, and may
carry `current_expectation` (`status`, `reason`).

A transaction whose dependent step could not run carries
`{"name": "...", "request": null, "response": null, "skipped": "<reason>"}` so
the omission is visible rather than silently absent.

## Secret handling

- `Authorization`, `Proxy-Authorization`, `Cookie`, `Set-Cookie`, `X-Api-Key`,
  `X-Scim-Token` and `Scim-Token` header values are replaced with
  `[REDACTED]`.
- The live token is scrubbed from every string in the fixture, including request
  and response bodies.
- The writer refuses to persist a fixture whose serialised text still contains
  the token (`SecretLeakError`, exit 2).

Never add a tenant id or client secret to a fixture. Use a short tenant label in
`--tenant`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | capture written, replay reported, or scenarios listed |
| 1 | `replay --assert-status` found a status mismatch |
| 2 | usage error or a secret would leak into a fixture |
| 3 | fixture could not be read/written, or the server could not be reached |

## Safety

A full-cycle capture creates, mutates and deletes a uniquely-suffixed user and
group on the target install. It never targets a break-glass account by name. Run
it only against an install you are willing to mutate, and never against
production without the operator's agreement.

## Conformance gate (FAR-3553)

`gate.py` runs the pinned python-scim checks against a SCIM 2.0 endpoint:

```bash
# From backend/ (Docker required): boots the shipped-front-door compose stack,
# generates an ephemeral test token and cleans up in a finally.
uv run --no-build --no-sync \
  --with scim2-tester==0.6.6 \
  --with "scim2-client[httpx2]==0.14.1" \
  --with scim2-models==0.12.7 \
  python ../scripts/scim_conformance/gate.py --compose

# Against a live install; the token comes from the named environment variable.
uv run --no-build --no-sync \
  --with scim2-tester==0.6.6 \
  --with "scim2-client[httpx2]==0.14.1" \
  --with scim2-models==0.12.7 \
  python ../scripts/scim_conformance/gate.py \
  --base-url https://control.example.test --token-env FARNA_CONTROL_SCIM_TOKEN
```

### Strict gate

The gate is strict: **every** `ERROR`, `DEVIATION` or `CRITICAL` result is an
unexpected failure and fails the gate. There is no expected-failure registry,
ticket-keyed marker or other tolerance path.

The only exclusions are intentionally unsupported protocol capabilities:
`ServiceProviderConfig` must declare `bulk`, `sort`, `etag` and
`changePassword` unsupported, and the gate asserts those declarations and
excludes any matching tester tag. A server that declares one of them supported
fails the gate.

The gate verifies the **supported SCIM subset** through the published front
door:

- discovery (`ServiceProviderConfig`, `Schemas`, `ResourceTypes`, required
  endpoint and methods)
- User and Group CRUD, filtering and PATCH
- lifecycle (deactivate/reactivate, delete, deleted-resource 404 and exclusion
  from lists)
- SCIM error envelopes and media types, including unauthenticated 401
- a synthetic IdP full cycle via `scim2-client`

It is **not** full RFC 7643/7644 coverage. Explicit non-goals remain
unsupported and are not claimed as covered:

- bulk (`/Bulk`) and sorting (`sortBy` / `sortOrder`)
- ETag, `meta.version` and conditional request handling
- `/Me` authenticated-subject alias
- POST `/.search` (search is supported only through `GET` with `filter`)
- `changePassword`
- per-tenant tokens (one shared boot-configured bearer targets one
  organisation)

See `docs/scim/conformance-matrix.md` for the full non-goal list.

The hermetic classifier self-test lives at
`backend/tests/e2e/scim_conformance/test_gate_classifier.py`.

Exit codes: `0` pass, `1` conformance failure, `2` usage error (including a
missing token), `3` environment or stack failure. The bearer token is never
printed or written to the optional `--report` JSON.
