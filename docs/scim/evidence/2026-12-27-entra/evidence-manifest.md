# Microsoft Entra recording, 2026-12-27 to 2026-12-28

Tenant label `entra-dev`, free plan.

| Fixture | Recorded (UTC) | Build (deploy job finished) |
|---|---|---|
| [entra-users-lifecycle.json](entra-users-lifecycle.json) (31) | 12-27 18:41 to 21:06 | `80b713d972c2a0f61dc546ae0105873538fdf8e0` (12-27 16:43) |
| [entra-idle-probes.json](entra-idle-probes.json) (19) | 12-27 21:45 to 12-28 04:26 | `198f7635c305137000cd4fae7845eb162061fb38` (12-27 21:38) |
| [entra-delete-recreate.json](entra-delete-recreate.json) (8) | 12-28 04:58 to 05:53 | `5affdf4e5760bea32cedd8c0b632627026a7a85f` (12-28 04:45) |

## How this was recorded

- All traffic went through a logging relay: Tailscale Funnel, then the relay,
  then the maintainer's live install. The relay recorded each exchange. It sits
  in front of the shipped front door, so it could have affected headers.
- The raw recordings are not in this repository. The fixtures were produced from
  them by `scim_conformance import-relay`, which drops every header outside a
  short allow-list and replaces addresses and identifiers with placeholders.
  Transaction names end in `#<line>`, the position in the raw recording.
- No build readout was captured at recording time. Each `build_sha` is
  **derived** from the history of the deploy workflow: the last run whose
  production deploy job ran and finished before the exchange. Runs that
  concluded success but were throttled deployed nothing and are ignored. A
  change made outside that workflow would not show up.
- Statements marked **self-reported** come from the operator and have no
  captured exchange behind them.

## What happened

| Step | Exchanges | Result | Class |
|---|---|---|---|
| Connection test: `GET /Users?filter=userName eq "<random uuid>"` | `#0`, `#1` | `200`, empty | observed; which request was Test Connection is self-reported |
| Create two users (no `name` or `emails` sent) | `#2` to `#6` | `201` | observed |
| Deactivate (`Replace`, `active` `"False"`) | `#13` | `200`, `active` false | observed |
| Update `displayName` | `#17` | `200` | observed |
| Reactivate (`Replace`, `active` `"True"`) | `#22` | `200`, `active` true | observed |
| Soft delete: `active` `"False"` and a prefixed `userName` | `#28` | `200` | observed; that the operator's action was a soft delete is self-reported |
| Permanent delete (`DELETE`) | `#54` | `204` | observed |
| Recreate (`POST`, same `externalId` and `userName`) | `#55` to `#57` | `201`, **same resource `id` as before the delete** | observed |
| `GET` by id after the delete | none | not requested | not tested |
| Groups | none | the free plan cannot assign groups to an application | not tested |
| `/Schemas`, `/ResourceTypes`, `ServiceProviderConfig` | none | Entra never requested them | not evidenced |

The other exchanges are Entra's periodic lookups for a user that does not exist.

Notes:

- `externalId` carried the value of Entra's `mailNickname`, not a directory
  object id.
- At `#17` only `displayName` was patched, yet the returned `name` changed too.
- The contract does not say whether a recreate after `DELETE` may return the old
  `id`. RFC 7644 section 3.6 says operations on a deleted `id` must answer
  `404`, so this is an open question, not a pass.

## Criteria

No criterion is passed.

| Criterion | Status | What exists |
|---|---|---|
| AC2 Entra full cycle | blocked | User create, update, deactivate, reactivate and delete observed. No discovery reads, no groups, no provisioning log. |
| AC3 Filters | blocked | Only `userName eq` observed. |
| AC4 PATCH | blocked | Capitalised `Replace` with string booleans observed. No group operations. |
| AC5 Lifecycle | blocked | Delete and recreate observed. No `GET` after delete and no operator ban step. |
| AC6 Media type and errors | blocked | `application/scim+json` observed. No error response. |
| AC7 Discovery | blocked | Entra requested no discovery document. |
| AC8 to AC12 | blocked | No database reads, audit reads, token tests or front-door tests were recorded. |
| AC13 Real install | blocked | Live install, but no deployment readout or Postgres output, and the relay was in the path. |
| AC14 Evidence | blocked | See below. |

## Replay and sign-off

- `backend/tests/unit/scim/test_scim_recorded_idp_replay.py` replays these
  fixtures in CI through the real routes on SQLite, with the two database
  functions behind deactivate and delete faked. It is a regression check. It is
  **not** the `replay-report.json` AC14 asks for, which has not been produced.
- There is no sign-off: no criterion is passed. No provisioning log export from
  the IdP was saved.
