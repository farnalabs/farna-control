# SCIM 2.0 documentation index

This folder holds the SCIM 2.0 provisioning documentation, the frozen acceptance
contract and the conformance evidence plan. SCIM is **disabled by default and
planned for Beta**; it is not yet advertised, and it must not be enabled in
production until the Okta and Microsoft Entra conformance runs (FAR-3239) pass
and the external claim flip is approved.

## Documents

| Document | What it is |
|---|---|
| [provisioning.md](provisioning.md) | **DRAFT** operator guide: scope, enabling, endpoints, front-door routing, rate limits, supported capabilities, lifecycle, non-goals and known gaps. |
| [okta-setup.md](okta-setup.md) | **DRAFT** Okta SCIM 2.0 setup guide, pending the FAR-3239 conformance run. |
| [entra-setup.md](entra-setup.md) | **DRAFT** Microsoft Entra setup guide, pending the FAR-3239 conformance run. |
| [security-questionnaire.md](security-questionnaire.md) | **DRAFT** security questionnaire answer bank with evidence pointers; no claim of completed IdP validation. |
| [acceptance-contract.md](acceptance-contract.md) | The frozen acceptance contract (AC1 to AC14): the observation that must pass and the evidence artefact required for each. |
| [baseline.md](baseline.md) | The current conformance baseline. Every criterion is currently **blocked** pending the FAR-3239 live runs. |
| [conformance-matrix.md](conformance-matrix.md) | Readable companion view of what this build implements, partially implements and deliberately does not support. |
| [conformance-matrix.yaml](conformance-matrix.yaml) | The machine-readable source of truth for the conformance matrix. |
| [shared-deployment-prerequisites.md](shared-deployment-prerequisites.md) | Why SCIM is single-organisation and self-hosted only, and what a shared deployment would require first. |

The record/replay harness is documented in
`scripts/scim_conformance/README.md`.

## What Duncan needs to supply

The epic's definition of done requires a full provisioning cycle from **Okta**
and from **Microsoft Entra**. Both need a developer tenant (free tier is fine)
and a provisioning app pointed at a self-hosted install. Supply the following
through the usual credential channel (do not commit secrets):

### The install

1. A fresh self-hosted install reachable at a stable HTTPS URL through the
   shipped front door.
2. SCIM enabled with a strong token:

   ```text
   FARNA_CONTROL_SCIM_ENABLED=true
   FARNA_CONTROL_SCIM_TOKEN=<at least 32 random characters>
   FARNA_CONTROL_SCIM_DEFAULT_ORG_ID=<uuid of the target organisation>
   ```

3. At least one active admin and one break-glass account in that organisation.
4. The install's build SHA, so the fixture provenance can record it.

### Okta

1. An Okta developer tenant (integration developer account).
2. A SCIM 2.0 app whose base URL is `<install-url>` and base path `/scim/v2`,
   authenticating with the bearer token above.
3. The Okta tenant URL (host label is enough for provenance) and an operator who
   can press **Provision User**, **Deactivate**, **Reactivate** and **Delete**,
   and export the provisioning log.

### Microsoft Entra

1. A Microsoft Entra tenant with an enterprise application using the
   **non-gallery** provisioning connector.
2. Tenant URL `<install-url>?tenantId=<anything>` and secret token = the same
   SCIM bearer token.
3. The "Test Connection" result and the provisioning log export.
4. A user and a group in scope so a full add/update/remove cycle is possible.

Never send the tenant id or token as a fixture value; the harness records only a
label such as `okta-dev` or `entra-dev`.

## Running a capture

The harness is a standalone CLI, not a pytest module. From the repository root:

```bash
python3 scripts/scim_conformance capture \
  --base-url https://control.example.test \
  --token-env FARNA_CONTROL_SCIM_TOKEN \
  --scenario discovery \
  --tenant entra-dev \
  --build-sha "$(git rev-parse HEAD)" \
  --out docs/scim/evidence/2026-12-12-entra/discovery.json
```

Then the full cycles:

```bash
python3 scripts/scim_conformance capture --base-url "$BASE_URL" --scenario okta-full-cycle \
  --tenant okta-dev --build-sha "$SHA" --out docs/scim/evidence/2026-12-12-okta/okta-full-cycle.json

python3 scripts/scim_conformance capture --base-url "$BASE_URL" --scenario entra-full-cycle \
  --tenant entra-dev --build-sha "$SHA" --out docs/scim/evidence/2026-12-12-entra/entra-full-cycle.json
```

Replay against the same (or a fresh) install. The harness remaps the
server-assigned resource id from each replayed create response into the later
id-scoped requests, so a full write cycle replays even though the create returns
a new id and the captured resource was deleted during cleanup.

```bash
python3 scripts/scim_conformance replay --base-url "$BASE_URL" \
  --token-env FARNA_CONTROL_SCIM_TOKEN \
  --fixture docs/scim/evidence/2026-12-12-entra/discovery.json \
  --assert-status --report docs/scim/evidence/2026-12-12-entra/replay-report.json
```

The token may come from `--token` or from the environment variable named by
`--token-env` (default `FARNA_CONTROL_SCIM_TOKEN`). Prefer the environment form
so the secret does not land in shell history.

## What the fixtures must not contain

- The bearer token, any cookie, or any other secret. `Authorization`,
  `Proxy-Authorization`, `Cookie`, `Set-Cookie` and API-key headers are replaced
  with `[REDACTED]`, and the harness refuses to write a fixture whose serialised
  text contains the live token.
- Tenant ids or client secrets. Use a short tenant label in provenance.

A fixture that contains a secret is invalid evidence and must be re-captured.

## Then what

Fill in `evidence-manifest.md` per AC1 to AC13, with the provenance class for
each artefact. Update [baseline.md](baseline.md) from blocked to the observed
outcome. Do not edit a capture to turn a failure into a pass: the failure is the
evidence.

The drafted guides ([okta-setup.md](okta-setup.md), [entra-setup.md](entra-setup.md))
and the [security questionnaire answer bank](security-questionnaire.md) must be
reviewed against the recorded run before any of them is presented as validated
or any availability claim is flipped.

## Front-door end-to-end proof (FAR-3237)

The static parity gate (`scripts/check_scim_frontdoor_parity.py`) proves the
shipped proxy configs route `/scim/`. The compose-backed end-to-end suite proves
the behaviour over HTTP through the shipped front door (`deploy/nginx/default.conf`)
against a real migrated backend: SCIM `401`/`200`/`404`/`413`/`429` responses
with the SCIM media type and envelopes, the SPA fallback for client routes, and
no SPA capture of `/scim`. Every shipped nginx front door keeps the bare `/scim`
canonicalisation redirect relative (`absolute_redirect off`), so a front door
published on a non-default port returns a `Location` that preserves the client's
origin and port (FAR-3493). Run it locally with Docker:

```bash
cd backend
uv sync --frozen
uv run --no-build --no-sync pytest tests/e2e/scim_frontdoor -m e2e -q --tb=short --timeout=1800 -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings
```

See [the test README](../../backend/tests/e2e/scim_frontdoor/README.md) for what
it boots and asserts. CI runs it in the dedicated `scim-frontdoor-e2e` job.

## Automated conformance gate (FAR-3553)

`scripts/scim_conformance/gate.py` is the CI-enforceable python-scim
conformance gate. It reuses the shipped-front-door compose stack above and runs
pinned `scim2-tester==0.6.6` discovery and CRUD/PATCH checks plus a
`scim2-client==0.14.1` synthetic IdP full cycle through the published front
door. The packages are ephemeral `uv run --with` pins and are deliberately not
added to the backend lockfile. In compose mode the gate generates its own
strong test SCIM token, raises the test stack's rate-limit ceiling so the cycle
is bounded, applies request pacing with bounded `Retry-After` handling on 429,
and tears down containers, volumes, network and the unique backend image in a
`finally`.

Run the compose-backed gate locally (Docker required; from `backend/`):

```bash
uv run --no-build --no-sync \
  --with scim2-tester==0.6.6 \
  --with "scim2-client[httpx2]==0.14.1" \
  --with scim2-models==0.12.7 \
  python ../scripts/scim_conformance/gate.py --compose
```

Run the hermetic classifier/helper self-test without Docker:

```bash
cd backend
uv run --no-build --no-sync pytest tests/e2e/scim_conformance/test_gate_classifier.py -q --tb=short --timeout=120 -W "error::pytest.PytestUnraisableExceptionWarning" --disable-warnings
```

The same gate can probe a live install with a token supplied only at runtime
(never commit a token):

```bash
uv run --no-build --no-sync \
  --with scim2-tester==0.6.6 \
  --with "scim2-client[httpx2]==0.14.1" \
  --with scim2-models==0.12.7 \
  python ../scripts/scim_conformance/gate.py \
  --base-url https://control.example.test \
  --token-env FARNA_CONTROL_SCIM_TOKEN
```

Live mode defaults to production-safe pacing (1.0 second between requests, 55
per 60-second window); override with `--min-interval`, `--window-seconds` and
`--max-in-window`. Exit codes: `0` pass, `1` conformance failure, `2` usage
error (including a missing token), `3` environment or stack failure.

`ServiceProviderConfig` declares `bulk`, `sort`, `etag` and `changePassword`
unsupported; the gate asserts those declarations, never counts them as
failures, and excludes any matching tester tag if one ever appears. No whole
tester tag is skipped.

### Known gaps: per-ticket expected-failure markers

The tester currently reports real gaps that are already ticketed. They are
expected failures keyed per ticket in `KNOWN_FAILURE_MARKERS` in
`scripts/scim_conformance/gate_core.py`; a failure is expected only when its
check title, resource type, attribute and reason match a narrow marker. Any
other `ERROR` or `DEVIATION` fails the gate. Do not add a blanket tag skip.
The tester's own reference equality tolerates a server-filled read-only
`displayName`; for an add/replace whose send value carries a nested manager
reference, the gate applies the same RFC 7643 section 2.4 tolerance and
accepts only a mismatch confined to that read-only `displayName` (any other
difference still fails).

| Ticket | Gap the marker covers |
|---|---|
| FAR-3549 | `active=false` lifecycle: deactivated resources must stay readable; deactivation is not DELETE |
| FAR-3550 | `attributes` / `excludedAttributes` response projection on `/Users`, `/Users/{id}`, `/Groups`, `/Groups/{id}` |
| FAR-3552 | POST `/.search` must answer 501 when unsupported and malformed-JSON / required-remove `scimType` codes |

When a ticket lands, delete its marker entries from `KNOWN_FAILURE_MARKERS` (the
comments name each ticket). Those checks must then pass; a still-failing check
is unexpected and fails the gate. The self-test
`backend/tests/e2e/scim_conformance/test_gate_classifier.py` pins that a
known-ticket failure is expected and an unknown failure fails the gate,
including a new failure on the same check title as a known marker.

### What the compose harness seeds

The reused SCIM front-door harness seeds the target organisation, the active
`admin` account via `FARNA_CONTROL_USERS`, a throwaway team licence and a
strong SCIM token. It does **not** seed a break-glass account; the break-glass
and last-admin acceptance checks (AC8/AC9) remain for the live capture
(`FAR-3239`) and need a small seed extension before they can move into the
automated gate.

CI runs this gate in the `scim-conformance-gate` job after the classifier
self-test. The job is path-gated to the gate, SCIM surface and compose inputs.
