# Okta recording, 2026-12-28 (group changes)

Tenant label `okta-dev`. Recorded 2026-12-28 from about 07:24 to 07:29 UTC.
Fixture: [okta-group-changes.json](okta-group-changes.json) (16 exchanges).
It continues the [2026-12-27 recording](../2026-12-27-okta/evidence-manifest.md)
against the same group and users.

Build: `5affdf4e5760bea32cedd8c0b632627026a7a85f`, which includes PR #4835. It
is **derived**, not read from the install: its production deploy job finished at
2026-12-28 04:45 UTC, and the deploy workflow runs between then and the
recording were throttled and deployed nothing. A change made outside that
workflow would not show up.

The recording method (logging relay, `scim_conformance import-relay`,
`#<line>` transaction names) is the one described in the 2026-12-27 manifest.
Statements marked **self-reported** come from the operator and have no captured
exchange behind them.

## What happened

| Step | Exchanges | Result | Class |
|---|---|---|---|
| Read the group before a push | `#20`, `#23`, `#26`, `#29`, `#32`, `#34` | `200` | observed |
| Push retry: group update echoing its own `id` (`400` on 2026-12-27) | `#21` | `200`, no change | observed; that the retry button was "Retry All Groups" is self-reported |
| Push retry: `add` with `display` (`400` on 2026-12-27) of a user who was already a member | `#22` | `200`, membership unchanged | observed |
| Rename echo with the name unchanged | `#24`, `#27`, `#30` | `200`, no change | observed |
| Remove a member | `#25` | `200`, member gone | observed |
| `add` with `display` of the remaining user, who was already a member | `#28` | `200`, membership unchanged | observed |
| Remove that member | `#31` | `200`, no members | observed |
| Rename the group | `#33` | `200`, new `displayName` | observed |
| Delete the group | `#35` | `204` | observed |

The live re-run of the two request shapes that failed before FAR-3644 passed.
Both `add` requests named a user who was already a member, so **adding a new
member by `PATCH` has not been observed** against real Okta.

## Gaps found

- **A removal made while pushes were failing was not re-sent (FAR-3656).** A
  member was removed in Okta while the pushes were returning `400`
  (self-reported). "Retry All Groups" succeeded, but the retry carried a rename
  echo and an `add` for the other user only (`#21`, `#22`, observed). The removed
  user stayed in the group on the install until they were added and removed again
  in Okta (self-reported; the requests are `#28` and `#31`). Okta's "Push Now"
  was not tried.
- **`meta.lastModified` did not change on member removal (FAR-3658).** It still
  equalled `meta.created` after `#25` and `#31`, and changed on the rename
  (`#33`). Observed. What it does when a new member is added was not observed.
  The fixture keeps the responses as recorded.

## Criteria

No criterion is passed. This run adds group member removal, group rename
and group delete to what the 2026-12-27 manifest lists; it saved no provisioning
log, deployment readout or database output.
