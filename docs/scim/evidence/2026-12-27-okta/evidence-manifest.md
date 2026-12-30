# Okta recording, 2026-12-27

Tenant label `okta-dev`. Recorded 2026-12-27 from about 18:54 to 19:03 UTC.
Fixture: [okta-users-groups.json](okta-users-groups.json) (20 exchanges).

Build: `80b713d972c2a0f61dc546ae0105873538fdf8e0` (deploy job finished 2026-12-27 16:43 UTC; the next deploy job
started 21:34 UTC).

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
| Connection test and imports (`GET /Users`, `GET /Groups`) | `#0` to `#4` | `200` | observed; which request was the console's test is self-reported |
| Create two users | `#5` to `#8` | filter `userName eq` `200`, then `201` | observed |
| Create a group with both members | `#9` | `201` | observed |
| Add members by `PATCH`, with `display` | `#10` | **`400` `invalidPath`** | observed |
| Profile update (`PUT`) | `#11`, `#12` | `200` | observed |
| Deactivate (path-less `replace`, `active` false) | `#13` | `200`, `active` false | observed |
| Reactivate | `#14` to `#17` | `200`, `active` true | observed |
| Group update echoing the group's own `id` | `#18`, `#19` | **`400` `mutability`** | observed |
| `DELETE` a user | none | Okta deactivates only and never sent `DELETE` | self-reported |
| Remove a group member | none | never sent | not tested |

The two `400` responses were a server defect (FAR-3644), fixed by PR #4835.
The recording is kept as observed; each of the two exchanges carries
`current_expectation` and the CI replay asserts `200`. The fix first reached
production after this recording; the live re-run on
[2026-12-28](../2026-12-28-okta/evidence-manifest.md) passed.

## Criteria

No criterion is passed.

| Criterion | Status | What exists |
|---|---|---|
| AC1 Okta full cycle | blocked | Create, `PUT` profile update, deactivate and reactivate observed. Not observed: `ServiceProviderConfig`, re-push of the same `externalId`, provisioning log. Okta never sent a user `DELETE` (it deactivates instead); the 2026-12-29 contract update records `PUT` as the Okta update form and the path-less `replace` as the Okta deactivation/deletion form. |
| AC3 Filters | blocked | Only `userName eq` observed. |
| AC4 PATCH | blocked | Path-less `replace` observed. The two failing shapes passed on 2026-12-28. |
| AC5 Lifecycle | blocked | Deactivate and reactivate observed. No delete. |
| AC6 Media type and errors | blocked | `application/scim+json` and two SCIM error documents observed. No `401`, `404` or `409`. |
| AC7 Discovery | blocked | Okta requested no discovery document. |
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
