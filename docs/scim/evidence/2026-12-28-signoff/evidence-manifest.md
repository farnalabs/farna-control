# SCIM acceptance checks against a live install, 2026-12-28

**This is not a sign-off.** AC7, AC12 and AC13 fail, and AC1, AC2, AC5, AC6, AC8, AC10, AC11 and AC14 are blocked. Because AC13 fails, the criteria marked passed below record what was observed, but none of them counts towards conformance: the contract judges conformance only on a PostgreSQL 16 install.

- Install: `https://scim.example.com`, through its shipped front door.
- Build: `5affdf4e5760bea32cedd8c0b632627026a7a85f`, unchanged during each capture and replay ([deployment.json](deployment.json)).
- Date: 2026-12-28, about 07:39 to 07:55 UTC.
- IdP tenants: **none**. All traffic was sent by the harness in `scripts/scim_conformance`, shaped by hand. Nothing here is Okta or Entra traffic.
- Run by: an automated coding agent working for the maintainer. No step is self-reported.
- Target: a dedicated test organisation. Writes were made only on users and groups created for this run (`scim-ac-<run>-*@example.com`), plus two requests aimed at the break-glass id that the route refuses.

The gaps below are tracked in FAR-3661.

## Criteria

| Criterion | Status | Artefacts | Class | Why |
|---|---|---|---|---|
| AC1 Okta full cycle | **blocked** | none here | - | Needs Okta traffic and its provisioning log. See the 2026-12-27 Okta recording (PR #4855) for the partial one. |
| AC2 Entra full cycle | **blocked** | none here | - | Needs Entra traffic, Test Connection and provisioning log. See the 2026-12-27 Entra recording (PR #4855) for the partial one. |
| AC3 Filters and pagination | passed | [filter-conformance.json](filter-conformance.json), [checklist](filter-conformance-checklist.md) | observed | Every listed filter returned the expected ids; the unsupported ones returned `400 invalidFilter`. No page exceeded 100, but this is weak evidence: only three users matched. |
| AC4 PATCH | passed | [patch-conformance.json](patch-conformance.json), [checklist](patch-conformance-checklist.md) | observed | All nine points observed. |
| AC5 Lifecycle | **blocked** | [lifecycle.json](lifecycle.json) | observed | Points 1, 2 and 4 hold, and reactivation returns `active` true. Not observed: an SSO login after reactivation (point 3) and the operator ban (point 5, no account was banned). No `operator-ban-evidence.txt`. |
| AC6 Media type and errors | **blocked** | [media-and-errors.json](media-and-errors.json), [canonical-error.json](canonical-error.json), [front-door.json](front-door.json), [discovery-truth-probes.json](discovery-truth-probes.json) | observed | `401`, `400`, `404`, `405`, `409` and `501` were SCIM error documents and successes were `application/scim+json`. A `500` was not provoked and `tooMany` needs a throttling burst. |
| AC7 Discovery truth | **failed** | [discovery.json](discovery.json), [discovery-truth-probes.json](discovery-truth-probes.json), [checklist](discovery-truth-checklist.md) | observed | `sort` and `etag` are advertised unsupported, yet exercising them returns `200`, not a SCIM error. |
| AC8 Break-glass | **blocked** | [break-glass.json](break-glass.json), [break-glass-before-after.sql.txt](break-glass-before-after.sql.txt) | observed, derived | Points 1 to 3 hold: absent from the listing (point 2 rests on a derived line in the SQL file, taken from the response before redaction), `404` to `GET`, `PATCH` and `DELETE`, database row unchanged. Point 4 (last-admin `409`) was not tried, because it means targeting a real admin account. |
| AC9 No global `active` change | passed | [accounts-active-before-after.sql.txt](accounts-active-before-after.sql.txt), [lifecycle.json](lifecycle.json) | observed | `accounts.active` stayed true through deactivate, reactivate, delete and recreate; only the membership markers changed. |
| AC10 Audit and atomicity | **blocked** | [audit-before-after.sql.txt](audit-before-after.sql.txt), [atomicity.json](atomicity.json) | observed, derived | 51 successful mutations had one success event each, machine-attributed and actor-less; 20 refused mutations had none; payloads hold no body or token. The last-admin `409` named in point 2 was not tried. |
| AC11 Token, rate limit, rotation | **blocked** | [front-door.json](front-door.json) | observed (point 1 and 2 only) | Missing, wrong and non-ASCII tokens returned a clean `401`. Not run: short-token refusal (needs a config change), rate-limit burst and rotation (not allowed on this install). |
| AC12 Front door | **failed** | [front-door.json](front-door.json) | observed | Points 1 and 2 hold. Point 4 does not: `GET /scim` returns `308` with `Content-Type: text/html` (the proxy's redirect page, not the SPA). Point 3 (SCIM disabled) is blocked: it needs a config change, so there is no `front-door-disabled.txt`. |
| AC13 Real Postgres, real install | **failed** | [deployment.json](deployment.json), [postgres.txt](postgres.txt) | observed | The database reports PostgreSQL **17.11**; the contract requires 16. Build SHA, readiness, migrations up to date and the proxied HTTPS path were observed. |
| AC14 Evidence and claims | **blocked** | this file, [replay-report.json](replay-report.json) | observed | Replay: 164 of 164 statuses match. There is no sign-off, because no IdP tenant was used and criteria fail or are blocked. |

## Findings

1. PostgreSQL 17.11, not 16 (AC13). Either the install or the contract has to change.
2. Bare `/scim` answers `308` as `text/html` (AC12 point 4). `/scim/` answers `404` as `application/json` with a problem-details body, not a SCIM error.
3. `sortBy`/`sortOrder` and a non-matching `If-Match` are silently ignored (AC7 point 4).
4. `count` above 100, `count=0` and `startIndex=0` are refused with `400`. RFC 7644 section 3.4.2.4. It expects them to be accepted and adjusted. The AC3 wording does not fail on this.
5. AC11 point 5 expects rotation without a restart. The build reads the token at boot only (`backend/src/<service>/auth/scim_auth.py`), so that point cannot pass as written.
6. A recreate after `DELETE` returns the **same** resource `id`. RFC 7644 section 3.6 says operations on a deleted id answer `404`; the contract does not say. Open, as in the Entra recording.
7. SCIM audit rows have no `request_id`, so an event can only be tied to a request by time, path and outcome.
8. Three refusals wrote no audit event: the unknown `/Bulk` path, the `405`, and a create without `userName`. The contract does not require one.

## Redaction

- Resources not created by this run appear as `<other-resource-N>` in list responses.
- Every UUID is replaced by a deterministic `00000000-0000-4000-8000-...` placeholder and every 32-hex object id by a `00000000000040008000...` placeholder; the same real id maps to the same placeholder across files. Replaying the break-glass fixture therefore sends a placeholder id and does not touch the real account.
- The live host origin is replaced by `https://scim.example.com`, and internal product, environment-variable and problem-type names are redacted.
- Platform request-id headers are dropped from recorded transactions.
- Self-reported: `front-door.json` is the second run of those requests. The first stopped with a local tool error (wrong Python version) before writing a file; its printed statuses were the same.
- `break-glass-before-after.sql.txt` omits some columns that were read and one other query; it states the derived result that the break-glass rows were unchanged.
- `postgres.txt` gives the database version number only, not the full `version()` string.
- No transaction was removed. No token is stored; `Authorization` headers are `[REDACTED]`.

## Replay limits

The replayer drops recorded `Authorization` headers. `front-door.json` was replayed with no token, so its wrong-token and non-ASCII-token entries only confirm a `401` without a token. Replay compares status codes, not bodies.

## Left on the install

SCIM delete is a soft delete. The run leaves 9 throwaway accounts whose memberships are SCIM-deleted, 8 deleted groups, 4 team-membership rows on those deleted groups, and the audit events. No throwaway user or group is live ([leftovers.sql.txt](leftovers.sql.txt); observed, except the audit events).
