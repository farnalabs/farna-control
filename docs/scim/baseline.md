# SCIM conformance baseline (FAR-3218)

Date recorded: 2026-12-12

Status: **BLOCKED for live capture.** The acceptance contract and the recording
harness are delivered. No live Okta or Microsoft Entra capture has been
performed, and no local SCIM-enabled Postgres install was captured in this
delivery. Nothing in this file is an observation of current SCIM behaviour.

## Why this is blocked

Two things are needed for a live baseline and neither is present:

1. **No Okta developer tenant access.** AC1 requires an Okta developer tenant
   with an SCIM 2.0 provisioning app pointed at the install. Duncan must create
   or supply it (see [README.md](README.md) for the exact inputs).
2. **No Microsoft Entra tenant access.** AC2 requires an Entra tenant with an
   enterprise application using the non-gallery SCIM provisioning connector.
   Duncan must create or supply it.
3. **No SCIM-enabled self-hosted install was available in this delivery
   worktree.** The harness was built and unit-tested with an injected
   transport, but not run against a real server. The delivery environment has no
   running instance with `FARNA_CONTROL_SCIM_ENABLED=true`.

The existing automated suites (`backend/tests/unit/scim/`,
`backend/tests/bdd/features/scim/`) are green. That is not conformance evidence
and is explicitly not a substitute for any criterion in the acceptance
contract.

## What is delivered

- [acceptance-contract.md](acceptance-contract.md): AC1 to AC14, each with the
  exact passing observation and the required evidence artefact.
- `scripts/scim_conformance/`: the standalone capture/replay CLI. See its
  [README](../../scripts/scim_conformance/README.md).
- [README.md](README.md): how Duncan supplies tenant access and how to run a
  capture.

## Criteria status

| Criterion | Status | Note |
|---|---|---|
| AC1 Okta full cycle | blocked | no Okta tenant |
| AC2 Entra full cycle | blocked | no Entra tenant |
| AC3 Filter conformance | blocked | needs captured IdP filters; FAR-3219 ships the widened comparison/logical grammar, while `externalId eq` remains rejected pending FAR-3226 |
| AC4 PATCH conformance | blocked | needs captured IdP PATCH bodies |
| AC5 Lifecycle truth | blocked | needs a live install and an operator ban step |
| AC6 Media type and errors | blocked | needs live responses |
| AC7 Discovery truth | blocked | needs live discovery responses |
| AC8 Break-glass untouched | blocked | needs a live database |
| AC9 No global active change | blocked | needs a live database |
| AC10 Audit provenance and atomicity | blocked | needs a live audit trail |
| AC11 Token strength, rate limiting, rotation | blocked | needs a live install; part of this AC may not yet be implemented |
| AC12 Front door, not the SPA | blocked | needs the shipped front door |
| AC13 Real Postgres, real install | blocked | no live install |
| AC14 Evidence and claims | blocked | no evidence folder exists yet |

**AC3 scope note (FAR-3219).** The filter parser implements a wider grammar
than AC3's original minimum: `eq`/`ne`/`co`/`sw`/`ew`/`pr`, `and`/`or`/`not`,
parentheses, and `emails.value`, `active` and `id` are supported, so
`userName co`, `emails.value eq` and logical filters return `200` with correctly
filtered resources. The `externalId eq` requirement is a FAR-3226 gap:
`externalId` is accepted on writes but not persisted yet, so filtering on it
returns `400 invalidFilter` until FAR-3226 adds it to the allowlist. AC3 live
capture remains blocked.

A blocked criterion is not passed. It does not block shipping the contract or
the harness, which is the deliverable of FAR-3218.

## Unblock checklist

When both tenants and an install exist:

1. Deploy a fresh install at a stable URL with SCIM enabled (see
   [README.md](README.md)).
2. Record the build SHA and Postgres/Alembic state (`deployment.json`,
   `postgres.txt`).
3. Capture the discovery scenario first (`scim-conformance capture --scenario
   discovery`) and verify AC7/AC12 before touching user data.
4. Capture `okta-full-cycle` and `entra-full-cycle` against the same install.
5. Run every fixture (discovery and both full cycles) through
   `scim-conformance replay --assert-status`; the harness remaps each
   server-assigned id from the replayed create response into the later
   id-scoped requests.
6. Fill in `evidence-manifest.md` and replace the rows above with the observed
   outcome.

Only then may FAR-3217 claim conformance.
