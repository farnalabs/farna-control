# SCIM conformance record/replay harness

Standalone CLI that drives a live SCIM 2.0 server with a bearer token, records
each exchange into a redacted JSON fixture, and replays the recorded requests
against a live server. It is part of the acceptance contract in
[`docs/scim/acceptance-contract.md`](../../docs/scim/acceptance-contract.md)
(FAR-3218).

It is deliberately **not** a pytest module. It has no live server in CI, so it
must never auto-collect.

## Requirements

Python 3.12, standard library only. No project dependencies, no network unless
you run it.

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
