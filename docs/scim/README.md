# SCIM conformance evidence: operator guide

This folder freezes the SCIM acceptance contract and records the evidence that
satisfies it. Start with [acceptance-contract.md](acceptance-contract.md); the
current status is in [baseline.md](baseline.md).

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

Replay the read-only discovery fixture against the same (or a fresh) install.
The write-cycle fixtures are not replayed for status agreement: they create
server-assigned resource ids and mutate then delete state, so a replay cannot
reproduce the captured id-scoped GET/PATCH/DELETE requests. Their conformance is
judged from the captured transactions (AC1 to AC5), not from replay.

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
