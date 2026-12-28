# SCIM conformance baseline (FAR-3218)

Date recorded: 2026-12-12. Updated 2026-12-28 (FAR-3239).

Status: **PARTIAL live recordings; no criterion passed.** Okta and Microsoft
Entra traffic has been recorded against a live install and is committed,
anonymised, under [evidence/](evidence/). It covers parts of several criteria.
Each folder's `evidence-manifest.md` says what was and was not observed:

- [Okta, 2026-12-27](evidence/2026-12-27-okta/evidence-manifest.md)
- [Microsoft Entra, 2026-12-27](evidence/2026-12-27-entra/evidence-manifest.md)

## What still blocks a pass

1. Okta group membership updates failed live (FAR-3644). The defect is fixed,
   but has not been re-run against Okta.
2. Entra groups are untested: the free plan cannot assign groups to an
   application.
3. Neither recording includes discovery requests, database reads, audit reads,
   token tests, provisioning log exports or a replay report.
4. Some contract steps do not match what the IdPs did: Okta never sends `DELETE`
   (AC1 step 6) and updates with `PUT` (AC1 step 3); Entra requested no
   discovery document (AC2).

The automated suites, including the CI replay of these recordings, are not a
substitute for any criterion in the acceptance contract.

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
| AC1 Okta full cycle | blocked | partial recording |
| AC2 Entra full cycle | blocked | partial recording; no groups, no discovery |
| AC3 Filter conformance | blocked | only `userName eq` observed. FAR-3219 ships the wider grammar; `externalId` is persisted and supported in filters |
| AC4 PATCH conformance | blocked | partial; Okta group shapes need a live re-run |
| AC5 Lifecycle truth | blocked | partial; no operator ban step |
| AC6 Media type and errors | blocked | partial |
| AC7 Discovery truth | blocked | neither IdP requested discovery |
| AC8 Break-glass untouched | blocked | needs a live database |
| AC9 No global active change | blocked | needs a live database |
| AC10 Audit provenance and atomicity | blocked | needs a live audit trail |
| AC11 Token strength, rate limiting, rotation | blocked | needs a live install; part of this AC may not yet be implemented |
| AC12 Front door, not the SPA | blocked | not tested; recordings went through a relay |
| AC13 Real Postgres, real install | blocked | live install, but no deployment or Postgres readout |
| AC14 Evidence and claims | blocked | manifests exist; no replay report, logs or sign-off |

A blocked criterion is not passed. Only a full pass lets FAR-3217 claim
conformance.

## Adding a recording

Import the new relay recording with `scim_conformance import-relay` into an
evidence folder (see the
[harness README](../../scripts/scim_conformance/README.md#recordings-from-a-logging-relay)),
then update that folder's manifest and the table above. The CI replay picks the
new fixture up by itself.
