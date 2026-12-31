# SCIM 2.0 acceptance contract (FAR-3218)

Status: **frozen contract, no criterion passed yet** (see [baseline.md](baseline.md)).

This document is the acceptance contract for the SCIM 2.0 conformance epic
(FAR-3217). It exists because the unit and BDD suites are green while genuine
RFC 7643/7644 conformance is roughly 35 per cent: the current tests pin the
implementation's behaviour, not the protocol. This contract defines the
observations that must hold before the epic can claim conformance, and the
evidence artefact that must exist for each one.

It does not fix SCIM behaviour. Behaviour fixes are separate tickets. It freezes
what "done" means and ships the harness that records IdP-shaped traffic into
replayable fixtures.

Normative references:

- [RFC 7643](https://www.rfc-editor.org/rfc/rfc7643) (SCIM core schema)
- [RFC 7644](https://www.rfc-editor.org/rfc/rfc7644) (SCIM protocol)
- Okta SCIM 2.0 provisioning behaviour
- Microsoft Entra ID (Azure AD) SCIM 2.0 provisioning behaviour

## Terms and provenance

Every observation in this contract carries one of three provenance classes.
They are never collapsed into a single "verified" label.

| Class | Meaning |
|---|---|
| **observed** | Captured from a live HTTP exchange by `scripts/scim_conformance` (status, headers, body) or read from the live database. |
| **derived** | Computed from observed data by a documented rule (for example, "GET after DELETE returned 404"). |
| **self-reported** | Asserted by an operator or by the IdP UI without a captured exchange. A self-reported fact may support a decision but is never presented as observed. |

A passing criterion needs at least one **observed** artefact. Self-reported
evidence alone never passes a criterion.

## Environment

Conformance is judged only on a **real self-hosted install** reached through
**the shipped front door**:

- PostgreSQL 17.11 (the verified target install; not SQLite — the test-only SQLite backend is not a valid target. The product's supported range is PostgreSQL 16, 17 and 18).
- `FARNA_CONTROL_SCIM_ENABLED=true` and a configured `FARNA_CONTROL_SCIM_TOKEN`.
- `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` naming the target organisation.
- HTTPS through the shipped reverse proxy (Caddy/nginx), not a direct backend
  port and not an in-process FastAPI test client.
- A build whose SHA is recorded in the fixture provenance (`/api/v1/deployment`
  or the equivalent build readout).
- An organisation that contains at least one active admin and one break-glass
  account, so the safety criteria (AC8, AC9) are meaningful.

Each fixture records `provenance.base_url` (the install base URL: scheme and
host, with any trailing slash trimmed), `provenance.recorded_at`,
`provenance.build_sha`, `provenance.tenant` (the IdP tenant label supplied with
`--tenant`, never a tenant id or secret) and the harness tool version.

## Recording and replay

All live observations use the standalone harness in `scripts/scim_conformance`
(see its [README](../../scripts/scim_conformance/README.md)). The harness:

- drives a live base URL with a bearer token;
- records method, path, query, request headers (with secrets redacted), request
  body, response status, response headers and response body;
- writes a redacted JSON fixture;
- replays the recorded requests against a live server and reports status
  agreement, remapping each server-assigned resource id from the replayed create
  response into the later id-scoped requests.

It is deliberately a CLI, not a pytest module. It must never auto-collect or
run in CI, because CI has no live SCIM server.

Evidence artefacts live under `docs/scim/evidence/<date>-<idp>/` when a live
tenant is available. This contract refers to them by the names below. When a
tenant is unavailable the missing artefact is recorded as **blocked** in
[baseline.md](baseline.md); a blocked criterion is not passed.

---

## AC1: Okta full provisioning cycle

**Requirement.** A complete Okta provisioning cycle succeeds against the real
install, through the front door.

**Observation that passes.** Using the Okta developer tenant, a recorded capture
shows, in order:

1. `GET /scim/v2/ServiceProviderConfig` returns `200` with a SCIM
   `ServiceProviderConfig` document.
2. A user push creates the Okta-assigned user (`POST /scim/v2/Users` returns
   `201`, `active` is `true`).
3. An Okta profile update is applied: Okta updates a user with `PUT` (it
   replaces the whole user and does not send `PATCH` for a profile update).
   `PUT` returns `200`, and a following `GET` shows the updated
   `userName`/`name`.
4. Okta deactivates the user (path-less `replace` with `active: false`, `200`);
   a following `GET` shows `active` `false`.
5. Okta reactivates the user (path-less `replace` with `active: true`, `200`);
   a following `GET` shows `active` `true`.
6. Okta never sends `DELETE` for a user. Deleting a user in Okta deactivates
   them instead (a path-less `replace` with `active: false`); the user stays
   present with `active` `false` and a following `GET` returns `200` showing
   `active` `false`. The absence of a user `DELETE` is operator-reported in the
   2026-12-27 Okta recording and confirmed as the contract rule on 2026-12-29.
   (A group `DELETE` was observed on 2026-12-28 and is expected.)
7. Okta re-pushes the same person (`POST` with the same `externalId`) and the
   request succeeds instead of returning a duplicate conflict.

The Okta provisioning log shows every operation as successful, and every
statement above is backed by a captured exchange.

**Evidence artefact.** `okta-full-cycle.json` fixture (captured with
`--scenario okta-full-cycle --tenant okta`) plus the Okta provisioning log
export (`okta-provisioning-log.txt`). The fixture's `transactions[].name`
values identify each step above.

---

## AC2: Entra full provisioning cycle including discovery and test connection

**Requirement.** A complete Microsoft Entra provisioning cycle succeeds,
including the endpoints Entra uses to validate a connection.

**Observation that passes.** Using the Entra tenant, a recorded capture shows:

1. `GET /scim/v2/ServiceProviderConfig` returns `200`.
2. `GET /scim/v2/Schemas` returns `200` and a SCIM `ListResponse` containing the
   User and Group schema resources with their `id` and `attributes`.
3. `GET /scim/v2/ResourceTypes` returns `200` and a `ListResponse` describing
   User and Group, including their `endpoint` values (`/Users`, `/Groups`).
4. The Entra "Test Connection" succeeds. The connection test's discovery reads
   (ServiceProviderConfig, Schemas, ResourceTypes) and its probe filter request
   are all `2xx`; there is no `400`, `401`, `404` or `500` in the capture.
5. An Entra user is created, updated, deactivated and deleted with the same
   lifecycle truth as AC1, and a group is created with a member added and
   removed.
6. Entra reports the provisioning job as successful for the test user and group.

**Evidence artefact.** `entra-full-cycle.json` fixture (captured with
`--scenario entra-full-cycle --tenant entra`) plus the Entra provisioning log
export (`entra-provisioning-log.txt`) and a screenshot or text export of the
successful "Test Connection".

---

## AC3: Filter conformance for IdP-emitted filters

**Requirement.** The server correctly evaluates the filter strings Okta and
Entra actually send, and rejects unsupported filters with a SCIM
`invalidFilter` error.

**Observation that passes.** The capture shows all of the following filter
requests returning `200` with the correct resource:

| Filter (exact string form) | Emitted by | Expected result |
|---|---|---|
| `userName eq "<email>"` | Okta, Entra | exactly the matching user |
| `displayName eq "<group name>"` | Okta, Entra | exactly the matching group |
| `id eq "<uuid>"` | Okta (group membership), Entra | exactly the matching resource |
| `externalId eq "<idp-object-id>"` | Okta, Entra | exactly the matching user or group |
| `userName co "<fragment>"` | implementation extension (FAR-3219) | users whose `userName` contains the fragment |
| `emails.value eq "<email>"` | implementation extension (FAR-3219) | exactly the matching user |
| `userName eq "<email>" and active eq true` | implementation extension (FAR-3219) | active users matching `userName` |

The comparison grammar is wider than the minimum rows above: the parser accepts
`eq`, `ne`, `co`, `sw`, `ew` and `pr`, combines them with `and`, `or` and `not`,
supports parentheses, and exposes `userName`, `displayName`, `emails.value`,
`active`, `externalId` and `id` on Users (`displayName`, `externalId` and `id`
on Groups). `externalId` is persisted per organisation on the membership (Users)
and the team (Groups) and echoed when present. Every supported filter must
return `200` with the correctly filtered resources, not `400`.

For each supported filter the response's `totalResults` and `Resources[].id`
are asserted in the fixture, not merely the status code.

For each **unsupported** filter below the response is `400` with
`Content-Type: application/scim+json`, a
`urn:ietf:params:scim:api:messages:2.0:Error` envelope, `scimType` of
`invalidFilter`, and no resource data:

- `name.givenName sw "A"`
- `meta.lastModified gt "2026-01-01T00:00:00Z"`
- `userName gt "x"` (unsupported operator)

A filter that is accepted but silently ignored (returning unrelated rows or the
whole page) fails this criterion. A substring `LIKE` over the raw filter string
does not satisfy it.

`startIndex`/`count` pagination is exercised in the same capture: the page size
is bounded by the server (never larger than the advertised `filter.maxResults`),
and `totalResults` is the unpaged count.

**Evidence artefact.** `filter-conformance.json` fixture plus the assertions in
`filter-conformance-checklist.md`. The checklist names each filter string and
the observed `totalResults`/`id` or the observed error envelope.

---

## AC4: PATCH conformance

**Requirement.** PATCH accepts the operation shapes both IdPs send, applies
them case-insensitively, and rejects an unknown path with `invalidPath`.

**Observation that passes.**

1. User deactivation with a path-less `replace` whose value object carries
   `active`: `{"op": "replace", "value": {"active": false}}` (Okta form)
   returns `200`, and a following `GET` shows `active` `false`.
2. User deactivation with `{"op": "Replace", "path": "active", "value": false}`
   (Entra form) returns `200` and has the same effect.
3. `{"op": "Add", ...}` and `{"op": "Remove", ...}` are accepted in any
   letter case (`add`, `Add`, `ADD`; `remove`, `Remove`, `REMOVE`), and an
   unsupported verb (for example `"merge"`) returns `400` with
   `scimType` `invalidSyntax`.
4. A PATCH with an unknown `path` (for example `path: "nickName"` or
   `path: "name.nickName"`) returns `400` with `scimType` `invalidPath` and no
   change is persisted.
5. Group member add: `{"op": "add", "path": "members", "value": [{"value":
   "<user-id>"}]}` returns `200`; a following `GET /Groups/{id}` lists the
   member.
6. Group member remove by value selector:
   `{"op": "remove", "path": "members[value eq \"<user-id>\"]"}` returns `200`;
   a following `GET` does not list the member.
7. A group member PATCH with `{"op": "replace", "path": "members", "value":
   [{"value": "<user-id>"}]}` (Entra form) replaces the membership set exactly,
   adding and removing to match the payload.
8. A group member PATCH whose entries carry `display` (Okta form) returns `200`
   and the `display` value is ignored.
9. A path-less `replace` whose value object carries the group's own `id` with a
   new `displayName` (Okta form) returns `200` and renames the group; a
   different `id` returns `400` with `scimType` `mutability`.

**Evidence artefact.** `patch-conformance.json` fixture plus
`patch-conformance-checklist.md`, one row per operation form, naming the request
body and the before/after `GET` result.

---

## AC5: Lifecycle truth

**Requirement.** Delete, deactivate, reactivate and recreate have truthful,
reversible semantics. An operator ban is never silently lifted by a re-push.

**Observation that passes.**

1. `DELETE /scim/v2/Users/{id}` returns `204`; a following
   `GET /scim/v2/Users/{id}` returns `404` with a SCIM error envelope. The
   deleted user is absent from a `GET /Users?filter=userName eq "<email>"`
   listing.
2. `PATCH active=false` returns `200`; a following `GET` returns `200` and
   shows `active` `false`; the user remains present in `GET /Users` and matches
   an `active eq false` filter, while `active eq true` excludes it (returned
   with `active` `false` consistently on every read path; only the DELETE in
   step 1 makes the resource absent — GET `404` and excluded from the list).
3. `PATCH active=true` returns the account to `active` `true`, and a login by
   the re-activated user follows the normal SSO path.
4. After a delete, `POST /Users` with the **same `externalId` and `userName`**
   succeeds (no permanent `409`), and the identity is usable again. Recreating
   the user revives the SAME Farna Control user id and account, with its history
   kept. This is an intended departure from RFC 7644 section 3.6, which expects
   a deleted resource's id to return `404` from then on.
5. If an operator has banned the account (operator-level ban, not a SCIM
   deactivation), the re-push in step 4 does **not** lift the ban. The response
   may be `201` or `200`, but a following `GET` shows `active` `false` (the
   effective active is the global account flag AND a live membership) and an
   SSO login attempt is refused, so the account remains blocked.

Step 5 is the anti-regression for the re-create path: re-creating a user must
not be a covert un-ban.

**Evidence artefact.** `lifecycle.json` fixture covering steps 1 to 4, plus
`operator-ban-evidence.txt` recording the ban (applied out of band), the
re-push exchange from the fixture, and the still-blocked `GET`/login results.
The ban step is marked self-reported where the operator applies it by hand.

---

## AC6: Media type and error envelope

**Requirement.** SCIM responses and requests use the SCIM media type, and every
error is a SCIM error document.

**Observation that passes.**

1. Every successful SCIM response carries
   `Content-Type: application/scim+json` (a `; charset=` parameter is allowed).
2. The server accepts request bodies sent as `application/scim+json` and rejects
   a body sent as `text/plain` with `415` (or `400`) and a SCIM error envelope.
3. `401` for a missing or wrong token is a SCIM error document, not a FastAPI
   `{"detail": "..."}` string, and carries `WWW-Authenticate: Bearer`.
4. `404`, `400`, `409` and `500` responses are all SCIM error documents with
   `schemas: ["urn:ietf:params:scim:api:messages:2.0:Error"]`, a string
   `status`, and a `detail`. Keyword errors carry the matching `scimType`
   (`invalidFilter`, `invalidPath`, `invalidValue`, `uniqueness`, `tooMany`,
   `invalidSyntax`).
5. One captured error is pasted verbatim into the evidence file as the canonical
   example, and its fixture transaction is referenced by name.

**Evidence artefact.** `media-and-errors.json` fixture plus
`canonical-error.json` holding one complete observed error document and the
`transaction` name it came from.

---

## AC7: Discovery truth

**Requirement.** The discovery documents describe what the server actually
does, and all three are reachable with a bearer token.

**Observation that passes.**

1. `GET /scim/v2/ServiceProviderConfig` returns `200` with `patch.supported`
   `true`, `bulk.supported` `false`, `filter.supported` `true`, `sort.supported`
   `false`, `etag.supported` `false`, `changePassword.supported` `false`, a
   `filter.maxResults` value the server enforces, and the bearer
   `authenticationSchemes` entry.
2. `GET /scim/v2/Schemas` returns `200` with a `ListResponse`
   (`urn:ietf:params:scim:api:messages:2.0:ListResponse`) whose `Resources`
   contain the User schema (`urn:ietf:params:scim:schemas:core:2.0:User`) and
   Group schema (`urn:ietf:params:scim:schemas:core:2.0:Group`). Each schema
   lists `userName` (User) and `displayName` (Group) as required, and lists the
   `externalId` attribute both IdPs set.
3. `GET /scim/v2/ResourceTypes` returns `200` with a `ListResponse` whose
   `Resources` describe User and Group with `endpoint` `/Users` and `/Groups`.
4. No discovery document advertises a capability the capture shows failing:
   every `supported: true` entry has at least one successful captured use, and
   every `supported: false` entry is either absent or returns a SCIM error when
   exercised (bulk, sort, etag, changePassword).
5. Discovery never requires a browser session: without a token each endpoint
   returns `401` (AC12), and with a token each returns `200` with no cookie.

**Evidence artefact.** `discovery.json` fixture (captured with
`--scenario discovery`) plus `discovery-truth-checklist.md` mapping each
advertised capability to its captured use.

---

## AC8: Break-glass untouched

**Requirement.** SCIM never reads, modifies, deactivates or deletes a
break-glass account, and never defeats the last-admin guard.

**Observation that passes.**

1. Before and after the full cycle, a database read shows the break-glass
   account's `active`, `is_break_glass` and org membership unchanged.
2. The break-glass account does not appear in `GET /scim/v2/Users` results.
3. `DELETE` or `PATCH active=false` against the break-glass user's id does not
   deactivate it (the response is a SCIM error or a no-op that leaves
   `active` `true`), and a following database read confirms no change.
4. A mutation that would leave the organisation with no active admin is refused
   (`409`) and changes nothing (AC10 atomicity).

**Evidence artefact.** `break-glass-before-after.sql.txt` with the exact queries
and outputs, plus the captured refusal transactions in the full-cycle fixture.

---

## AC9: No global `accounts.active` change

**Requirement.** A SCIM deactivation is an org-membership deactivation, not a
global account deactivation.

**Observation that passes.**

1. A database read taken immediately before `PATCH active=false` shows the
   target's `accounts.active` and `org_memberships.deactivated_at` values.
2. Immediately after the successful deactivation, `accounts.active` is
   unchanged, while the target's `org_memberships.deactivated_at` is set.
3. Reactivation clears `org_memberships.deactivated_at`; `accounts.active`
   remains unchanged throughout.
4. Any path that changes `accounts.active` from SCIM is a failure, including
   the delete path.

**Evidence artefact.** `accounts-active-before-after.sql.txt` with the three
reads (before, after deactivate, after reactivate) and the captured SCIM
exchanges that bracket them.

---

## AC10: Audit provenance and atomicity

**Requirement.** Every SCIM mutation is attributable and atomic: it either
writes exactly one audit event consistent with the outcome, or changes nothing.

**Observation that passes.**

1. For each successful mutation (`create`, `update`/`PATCH`, `delete` for User
   and Group) exactly one audit event exists with the expected event type
   (`scim_user_created`, `scim_user_updated`, `scim_user_deleted`,
   `scim_group_created`, `scim_group_updated`, `scim_group_deleted`), machine
   attribution (`actor_user_id` NULL, `principal_kind` machine, the `scim`
   channel) and the resource id, with a success outcome.
2. A mutation the server refuses (unknown user `404`, last-admin `409`,
   invalid PATCH `400`) writes no success event and leaves the resource
   unchanged (a following `GET` equals the pre-mutation `GET`).
3. The audit row carries no secret, no raw request body and no token.
4. The audit trail's actor is the same on every event with the same machine
   attribution (never a fabricated human admin), so the provenance is not
   fabricated.

**Evidence artefact.** `audit-before-after.sql.txt` (the exact audit query and
its output before/after the cycle) plus `atomicity.json` holding the
pre/post `GET` pair for one refused mutation.

---

## AC11: Token strength, rate limiting and rotation

**Requirement.** The SCIM bearer credential is strong, throttled and rotatable.

**Observation that passes.**

1. An absent token returns `401` with `WWW-Authenticate: Bearer` and a SCIM
   error document; an invalid token returns the same shape.
2. A non-ASCII token returns a clean `401`, never an uncaught `500`.
3. A configured token shorter than 32 characters is refused at startup or by the
   configuration check, with an explicit error. The shipped default is empty
   (SCIM off).
4. Repeated authentication failures and requests above the configured rate are
   throttled with `429`, a `Retry-After` header and a SCIM error envelope; a
   normal full cycle never reaches the throttle.
5. Rotation through the runtime-configuration surface takes effect without a
   restart (adopted within the bounded 5-second in-process refresh window,
   single-flight and one store read per window per process, only for a
   bearer-bearing `/scim/v2...` request), is shared across processes/replicas,
   survives a restart and is re-encrypted by Fernet key rotation: the new token
   works within that window and the old token returns `401`; if the durable
   override store cannot be read the request fails closed `503` only after the
   lockout and request ceiling are enforced.

**Evidence artefact.** `token-and-rate.json` fixture (including the burst and
the rotation exchange) plus `config-check.log` showing the short-token refusal
and `rotation.md` recording the two token values as redacted labels
(`old`, `new`, never the secrets).

---

## AC12: Front door, not the SPA

**Requirement.** `/scim/v2/...` is always answered by the SCIM surface or an
API-shaped error. It is never served as the SPA shell.

**Observation that passes.**

1. With SCIM enabled, an unauthenticated `GET /scim/v2/Users` through the
   shipped front door returns `401` with a SCIM error document and
   `WWW-Authenticate: Bearer`. It is not `200`, not `302` to a login page, and
   not `text/html`.
2. With SCIM enabled, an unauthenticated `GET /scim/v2/ServiceProviderConfig`
   returns `401` in the same shape. Discovery is not anonymous.
3. With SCIM disabled, a request to `/scim/v2/Users` returns a `404` in the API
   error shape (JSON), not `200 index.html`. A bare `GET /scim` is also not a
   `200 text/html` shell.
4. No `/scim` response has `Content-Type: text/html`.

**Evidence artefact.** `front-door.json` fixture captured through the public
front-door URL, with the `content-type` headers included, plus one raw
`curl -i` transcript for the disabled case (`front-door-disabled.txt`).

---

## AC13: Real Postgres, real install

**Requirement.** Every criterion above was observed against a real install, not
a mock.

**Observation that passes.**

1. The fixture provenance records the deployed build SHA, and that SHA equals
   the install's own deployment readout at capture time.
2. The install's health endpoint returns ready, and the database reports
   `PostgreSQL 17.11` (recorded query output).
3. The Alembic revision is at head, with no pending migration reported at boot.
4. The request path includes the shipped reverse proxy (HTTPS, expected host),
   not a direct backend port or an in-process client.
5. The existing test suites are not used as a substitute for the live capture.

**Evidence artefact.** `deployment.json` (build readout, health body) and
`postgres.txt` (`SELECT version();` and `SELECT version_num FROM
alembic_version;`) inside the evidence folder.

---

## AC14: Evidence and claims

**Requirement.** Every claim made about conformance maps to a recorded
artefact, and the evidence is complete, redacted and replayable.

**Observation that passes.**

1. The evidence folder contains an `evidence-manifest.md` that lists, per
   criterion AC1 to AC13, the artefact(s) that prove it and their provenance
   class (`observed`, `derived` or `self-reported`). A criterion with no
   observed artefact is marked `blocked`, not `passed`.
2. Each fixture passes `scim_conformance replay --assert-status` against the
   same install (or a fresh one), and the replay report is stored as
   `replay-report.json`. The harness remaps the server-assigned resource id from
   each replayed create response into every later id-scoped `GET`/`PATCH`/`DELETE`
   path and request body, so a full write cycle replays against a fresh install
   (where the create returns a new id) and against the capture install (where the
   captured resource was already deleted during cleanup).
3. No fixture contains the bearer token, a cookie, or any other secret. The
   request headers show `[REDACTED]` where a secret was supplied.
4. Failures are recorded, not suppressed: a capture that observed a `500` or a
   wrong status keeps that transaction and marks the criterion failed. Removing
   or editing a transaction to make a criterion pass invalidates the whole
   evidence set.
5. The sign-off statement names the IdP tenants, the build SHA, the date and
   the person who ran the capture. Any self-reported step is named explicitly.

**Evidence artefact.** `evidence-manifest.md`, `replay-report.json` and the
individual fixtures and logs named under AC1 to AC13.

---

## Blocking rule

The contract and harness ship independently of tenant availability. Duncan
supplies the Okta and Entra developer tenants (see [README.md](README.md)). Until
both are available, AC1, AC2 and every criterion that depends on live traffic
are recorded as **blocked** in [baseline.md](baseline.md). A blocked criterion is
never silently treated as passed, and the epic's definition of done is not met.
