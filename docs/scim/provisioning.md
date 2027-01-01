# SCIM 2.0 provisioning operator guide (DRAFT)

> **Status: DRAFT. SCIM 2.0 provisioning is disabled by default, planned for
> Beta, and not yet advertised or enabled in production.** Do not enable it in
> production until the Okta and Microsoft Entra conformance runs (FAR-3239)
> pass and the external claim flip is approved. This guide records the
> behaviour built on this branch for review; it is not a launch statement.

This is the operator guide for the SCIM 2.0 provisioning surface. SCIM is an
machine-to-machine surface. Identity providers push users and groups into one
explicitly configured organisation. The only admin UI is for managing
[OAuth client credentials](oauth-client-credentials.md).

Related documents:

- [acceptance-contract.md](acceptance-contract.md): AC1 to AC14, the frozen
  acceptance contract and the evidence each criterion requires.
- [baseline.md](baseline.md): the current conformance status (blocked pending
  the FAR-3239 live runs).
- [conformance-matrix.md](conformance-matrix.md) and
  [conformance-matrix.yaml](conformance-matrix.yaml): the machine-readable and
  readable conformance matrix for every RFC 7643 and RFC 7644 capability.
- [shared-deployment-prerequisites.md](shared-deployment-prerequisites.md):
  why a shared or multi-tenant deployment is not supported and what it would
  require first.
- [okta-setup.md](okta-setup.md) and [entra-setup.md](entra-setup.md): drafted
  identity provider setup guides, pending the FAR-3239 conformance runs.
- [security-questionnaire.md](security-questionnaire.md): drafted security
  questionnaire answer bank with evidence pointers.
- [`docs/configuration-reference.md`](../configuration-reference.md): the SCIM
  environment variables and token rotation steps.

## Scope

SCIM 2.0 provisioning is **self-hosted and single-organisation only**. It is not
a multi-tenant or shared-deployment feature.

- A request authenticates with the shared bearer token
  (`FARNA_CONTROL_SCIM_TOKEN`) or with an access token from an
  [OAuth 2.0 client credentials](oauth-client-credentials.md) client. Both
  reach the same single organisation; there is no per-tenant token.
- One explicitly configured target organisation receives every write. The
  organisation is named by `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`. There is no
  first-organisation fallback: an enabled request without the setting fails
  closed.
- Per-tenant tokens are a documented prerequisite for any shared deployment,
  not a built feature. See
  [shared-deployment-prerequisites.md](shared-deployment-prerequisites.md).
- A SCIM Group maps to one Farna Control team in the target organisation.
  Group membership is org-scoped; there is no per-IdP-group fan-out to multiple
  teams.
- Provisioning is driven entirely by the identity provider. The admin UI only
  manages OAuth clients (created and rotated by system administrators only).

## Protected accounts

SCIM does not take over accounts it should not control.

| Request | Target account | Result |
|---|---|---|
| `POST /Users` | A system admin | `409` `uniqueness`, no change |
| `POST /Users` | A local-password account that is not a member of the target organisation | `409` `uniqueness`, no change |
| `PUT`, `PATCH`, `DELETE /Users/{id}` | A system admin | `403`, no change |

The `409` is the same response as any other `userName` collision. Each refusal
is recorded in the audit log with the reason `system_admin_protected` or
`local_account_protected`. System admins who are members stay readable and can
still be added to or removed from SCIM groups. This changes their team
membership and can change their team role: a group replace (`PUT`) re-adds each
member as `viewer`. A `PUT` or `PATCH` on a system admin returns `403` even when
it would change nothing, so an identity provider may report a sync error for
that user. To deprovision a system admin, remove the system admin grant first.

Accepting an invite link cannot reactivate a system admin's deactivated
membership.

Accounts created by SCIM or SSO without a local password, existing members, and
re-creating a user after `DELETE` work as before.

## SCIM-managed records and the hand-edit lock

SCIM marks an organisation membership or team when SCIM writes it (a create,
replace, patch or delete). While SCIM is operating for the organisation (the
surface is enabled, a token is configured, the organisation is the configured
`FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` target and the plan includes `scim`), a
marked record is locked against the changes the identity provider owns:

- **User (organisation membership).** `PUT /api/v1/admin/users/{user_id}`
  refuses a changed `is_active`; `POST /api/v1/admin/users/{user_id}/deactivate`
  and `POST /api/v1/admin/users/{user_id}/reactivate` are refused; inviting a
  deactivated SCIM-managed user back is refused; `POST
  /api/v1/admin/users/{user_id}/reset-password` is refused when the account is
  SCIM-managed in any organisation where SCIM is enforced, even if the caller's
  own organisation membership is unmarked (the local password stays untouched);
  and the system-admin
  `DELETE /api/v1/admin/orgs/{org_id}/members/{account_id}` and
  `POST /api/v1/admin/orgs/{org_id}/members/{account_id}/restore` routes are
  refused. Deactivation (`POST /api/v1/admin/users/{user_id}/deactivate`) is
  refused when the target is SCIM-managed, or belongs to a SCIM-managed team, in
  any organisation where the caller is a live admin — the organisations the
  deactivation definer applies to — not only the caller's current organisation.
  Adopting a SCIM-managed account into another organisation (setting a local
  password through `POST /api/v1/admin/users` or `POST
  /api/v1/admin/orgs/{org_id}/users`) is refused in the same way, whichever
  organisation's SCIM is enforcing the lock. Each refusal is `409` with a
  `scim_managed:` detail. SSO sign-in and invitation acceptance cannot
  reactivate a deactivated SCIM-managed membership, and invitation acceptance
  cannot set a local password on any SCIM-managed account. The organisation role
  stays editable.
- **Team (SCIM Group).** Renaming it (a changed `name` on
  `PATCH /api/v1/teams/{team_id}` or `PUT /api/v1/admin/teams/{team_id}`),
  deleting it, and adding or removing a member are refused with `409` (a
  `scim_managed:` detail), and SSO group mappings do not add members to it. Its
  description and its members' team roles stay editable.
- **Members of a SCIM-managed team.** While SCIM is enforced, a non-exempt
  account that belongs to a SCIM-managed team cannot be deactivated or removed
  from the organisation by hand (`PUT /api/v1/admin/users/{user_id}` with
  `is_active=false`, `POST /api/v1/admin/users/{user_id}/deactivate`, `DELETE
  /api/v1/admin/orgs/{org_id}/members/{account_id}`), nor by another membership
  removal path: `409` with a `scim_managed:` team-membership detail. System-admin
  and break-glass accounts are exempt from these team-membership guards.
  `POST /api/v1/admin/users/{user_id}/deactivate` and `DELETE
  /api/v1/admin/orgs/{org_id}/members/{account_id}` preserve their SCIM-managed
  team memberships and remove their other team memberships; a permitted `PUT
  /api/v1/admin/users/{user_id}` with `is_active=false` only tombstones the org
  membership and leaves all team memberships unchanged. Service account
  decommission is still allowed (it revokes keys and tombstones the account) and
  preserves any team membership on a SCIM-managed team, reporting how many were
  kept in the audit payload.

Team rename, delete and member add/remove mutations (hand edits and SCIM
writes) take the team row lock before checking the lock or applying the change,
and SSO group mappings take the team row lock before adding a member.
Existing-membership writes on the hand admin user and system-admin member
routes, existing-membership invitation acceptance and SSO provisioning, and SCIM
user membership writes take the membership row lock before checking SCIM state
or writing, and `account_is_scim_managed_anywhere` locks every membership row
for the account.
Locks are acquired in one order: membership rows by ascending organisation id,
then team rows by ascending team id, then the last-admin advisory lock. SCIM
user deactivation and deletion, and admin user deactivation, lock every target
membership row in ascending organisation-id order inside the bootstrap read
before the last-admin guard and definer, and SSO group mappings process
their matched mappings in ascending team-id order. Removing a member locks the
target's current-organisation team rows before the last-admin advisory lock and
takes no new team row lock after it. The removal step removes only memberships
whose team was in that pre-advisory locked set, re-checking each team's
`scim_managed` marker under the existing row lock; a membership added
concurrently in another team is left untouched. If a pre-locked team is
SCIM-managed the operation refuses with `409` (an exempt account instead keeps
that SCIM-managed team membership and removes the other pre-locked team
memberships).

The admin user list, team reads (`GET /api/v1/teams`, `GET /api/v1/teams/{id}`,
`GET /api/v1/admin/teams`) and the system-admin org member list report
`scim_managed` while the lock applies; the admin user list also reports
`scim_managed_anywhere` when the account is SCIM-managed in the enforced target
organisation, so the frontend can disable reset-password for a cross-organisation
managed account. The admin UI shows a Managed by SCIM badge and hint on the
Users, Teams and System Admin organizations pages and disables the matching
hand-edit controls. SCIM operates when it is enabled for the configured target
organisation, the plan includes `scim`, and either `FARNA_CONTROL_SCIM_TOKEN`
is configured or a live non-revoked OAuth client exists whose minter is
currently authorised (an active system administrator with live admin membership
of the organisation, never break-glass). The lock lifts when SCIM is disabled,
neither credential is live (token removed and no live OAuth client), another
organisation is the target, or the plan lacks `scim`; the stored marker is kept,
so the lock and the marking return when SCIM operates again. There is no override.
System-admin and break-glass accounts are never locked, including by the
team-membership guards, and their SCIM-managed team memberships are preserved
when they are deactivated or removed.

Evidence: `backend/src/farna/core/scim_managed.py`,
`backend/tests/unit/scim/test_scim_managed_lock.py`.

## Enabling the surface

The router is mounted only when all of the following hold:

| Requirement | Value | Notes |
|---|---|---|
| `FARNA_CONTROL_SCIM_ENABLED` | `true` | Default `false`. While false the router is not mounted, the `/scim/v2/...` routes do not exist, and the paths are absent from `/openapi.json`. |
| `FARNA_CONTROL_SCIM_TOKEN` | At least 32 characters, passing the entropy bar | Hot-reloadable, durable shared bearer seen by the identity provider. The environment seeds it; an admin runtime-config override is validated, encrypted and persisted in the deployment-wide store so every process adopts the rotation within the short in-process refresh window (5 seconds) without a restart and it survives a restart. The shipped default is empty. |
| `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` | UUID of the target organisation | Required whenever SCIM is enabled. Missing or malformed values fail closed. |
| Plan entitlement | The `scim` feature flag is granted by the Team-tier `identity` entitlement | A plan without it receives HTTP `402` with the SCIM error envelope (`scim is not available on your plan`). |

Startup refuses an enabled surface configured with a weak token. The strength
check rejects tokens shorter than 32 characters, tokens with fewer than eight
distinct characters, a short block repeated to fill the length, and a long
sequential run. The token itself is never logged. Generate one with
`openssl rand -base64 32`.

`FARNA_CONTROL_SCIM_TOKEN` is **hot-reloadable and durable**. A runtime-config
override through the admin API or UI is validated against the same strength bar
as the boot token, encrypted with the instance Fernet key and persisted in the
deployment-wide `system_config` store. Each API process refreshes that stored
override through a bounded in-process cache: at most one read per 5-second
refresh window (single-flight, shared by concurrent callers), so a rotation is
adopted within at most 5 seconds across processes and replicas without a
restart, for both authentication and the rate limiter's valid-token bypass, and
it survives a restart. The refresh is attempted only for a bearer-bearing SCIM
API request (`/scim/v2/...`): missing-bearer 401s, locked-out or throttled
requests and the bare `/scim` / `/scim/` paths never open a store transaction
per request. If the store cannot be read the request fails closed with the SCIM
`503` envelope only after the SCIM failed-auth lockout and request ceiling have
been enforced, so throttling still applies during a store outage. The stored
override is Fernet-encrypted data like the other encrypted stores: a Fernet key
rotation re-encrypts it (the rotation's `system_config` step), and reads fall
back to `FERNET_KEY_OLD` during the rotation window. Clearing the override
deletes the persisted value and reverts every process to the boot-time
environment token; update the environment value as well for a permanent
rotation. The token value is never logged or written into an audit payload. The
full variable table and rotation steps are in the SCIM section of
[`docs/configuration-reference.md`](../configuration-reference.md).

## Endpoint base and front-door routing

The SCIM router lives under `/scim/v2`:

| Method and path | Purpose |
|---|---|
| `GET /scim/v2/ServiceProviderConfig` | Capability discovery |
| `GET /scim/v2/Schemas` and `GET /scim/v2/Schemas/{schema_id}` | Schema discovery |
| `GET /scim/v2/ResourceTypes` and `GET /scim/v2/ResourceTypes/{resource_type_id}` | Resource type discovery |
| `GET /scim/v2/Users` | Filtered, paginated user list |
| `POST /scim/v2/Users` | Create a user, idempotent on `externalId` |
| `GET /scim/v2/Users/{user_id}` | Read one user |
| `PUT /scim/v2/Users/{user_id}` | Replace writable user attributes |
| `PATCH /scim/v2/Users/{user_id}` | Apply SCIM PATCH operations |
| `DELETE /scim/v2/Users/{user_id}` | Delete the SCIM resource (stamps deactivated_at + scim_deleted_at; idempotent) |
| `GET /scim/v2/Groups` | Filtered, paginated group list |
| `POST /scim/v2/Groups` | Create a group (team), idempotent on `externalId` |
| `GET /scim/v2/Groups/{group_id}` | Read one group |
| `PUT /scim/v2/Groups/{group_id}` | Replace group display name and members |
| `PATCH /scim/v2/Groups/{group_id}` | Apply SCIM PATCH operations |
| `DELETE /scim/v2/Groups/{group_id}` | Remove the group (team) |

Every shipped reverse proxy routes `/scim` to the backend instead of the SPA,
so an IdP request is never answered `200 text/html`:

- The nginx family (`deploy/nginx/default.conf`, `deploy/nginx/all-in-one.conf`,
  `deploy/fly/nginx.conf`, `deploy/helm/farna-control/templates/frontend-nginx-configmap.yaml`)
  proxies both an exact `location = /scim` and the prefix `location ^~ /scim/`
  to the backend, so bare `/scim` and `/scim/` answer the backend's SCIM `404`
  error envelope instead of redirecting. The `^~` prevents the SPA catch-all
  and the static-extension regex from capturing SCIM paths.
- Caddy (`deploy/caddy/Caddyfile`) matches both the bare `/scim` path and the
  `/scim/*` subtree in a dedicated `handle @scim` block placed before the
  installer and SPA catch-all.

Each front door has its own SCIM body cap and rate limit, separate from the
API:

- nginx: `client_max_body_size 2m`, dedicated `zone=scim` limit
  (`50r/s` per source address, `burst=100 nodelay`), and `limit_req_status 429`.
- Caddy: `request_body` cap of `2MB` and a dedicated `scim` rate-limit zone of
  `3000` events per one-minute window (about `50/s`). The `request_body`
  subdirective requires Caddy v2.10 or newer.

The front door is deliberately public with no mandatory CIDR allowlist, because
Entra does not publish stable egress ranges. Authentication is the backend's
shared bearer token, not network position.

With SCIM enabled, an unauthenticated request to `/scim/v2/...` is answered by
the backend with a `401` SCIM error document, never the SPA. With SCIM disabled,
the shipped reverse proxies still send the request to the backend, which answers
`404` in the API error shape rather than `200 index.html`. The native
single-port installer applies the same rule at its SPA fallback: the `/scim`
path space (a first path segment equal to `scim`, not lookalikes such as
`/scimfoo`) is excluded from the SPA `index.html` fallback, so an unmatched
SCIM path is a `404` JSON/SCIM error rather than the SPA shell whether SCIM is
enabled or disabled.

## Backend rate limiting and failed-auth lockout

The SCIM surface has its own limiter, separate from `/api/v1` and `/api/v1/auth`.
`FARNA_CONTROL_SCIM_RATE_LIMIT_ENABLED` (default `true`) gates it.

- **Request ceiling.** `FARNA_CONTROL_SCIM_RATE_LIMIT_REQUESTS` (default `60`)
  per `FARNA_CONTROL_SCIM_RATE_LIMIT_WINDOW_SECONDS` (default `60`) sliding
  window. A static bearer token is keyed by a digest of the presented
  credential, never the raw value; an OAuth access token is keyed by its client
  id and secret generation (another token for the same secret shares the
  bucket, a rotation starts a new generation's bucket, and older generations
  share one `:stale` bucket). A request with no bearer credential is keyed by
  source IP instead. The ceiling is deliberately not also keyed by source IP
  when a token is presented, because behind the shipped proxy every client
  shares the proxy address.
- **Failed-auth lockout.** `FARNA_CONTROL_SCIM_AUTH_MAX_FAILURES` (default
  `10`) failed authentications within
  `FARNA_CONTROL_SCIM_AUTH_FAILURE_WINDOW_SECONDS` (default `60`) per identity.
  The presented token and the source IP are tracked separately. Backoff
  escalates: 60 seconds on the first lockout, then 120, 240, and so on, doubling
  per strike and capped at one hour. The strike count survives the failure
  window, so re-arming escalates rather than resets. A successful authenticated
  request clears that identity's ladder.
- **Global ceiling.** 100 failed authentications per minute across all
  identities, so rotating tokens and source IPs cannot evade the per-identity
  counters.
- **Valid-token bypass.** A request presenting the configured SCIM token
  bypasses the failed-auth lockout (including the global ceiling), so another
  token's guesses cannot lock the valid identity provider out. It still consumes
  the request ceiling.

An exhausted bucket or an active lockout returns HTTP `429` with a `Retry-After`
header and the SCIM error envelope (`Content-Type: application/scim+json`,
`scimType: tooMany`), not an application Problem Details body.

The request ceiling uses the shared Redis registry. When Redis is not
configured the ceiling is disabled and a warning is logged; when Redis is
configured but unreachable at request time each check fails open with a
per-request warning. The failed-auth lockout is process-local and does not need
Redis, so a multi-process deployment keeps one counter per process.

## Supported capabilities

The conformance matrix records the full capability set. Summary:

### Discovery

- `GET /scim/v2/ServiceProviderConfig` returns `200` advertising `patch`
  supported (`true`), `filter` supported (`true`, `maxResults` `100`), and
  `bulk`, `sort`, `etag` and `changePassword` unsupported (`false`). It lists a
  Bearer authentication scheme.
- `GET /scim/v2/Schemas` returns a SCIM `ListResponse` containing the `User`
  schema, the `Group` schema and the enterprise user extension schema. Each
  schema lists `externalId` and the implemented attributes only.
- `GET /scim/v2/ResourceTypes` returns a SCIM `ListResponse` describing `User`
  and `Group`, including their endpoints `/Users` and `/Groups`, and the
  enterprise extension on `User`.
- Discovery is not anonymous. Every discovery endpoint requires the bearer token
  and returns `401` without one.

### Media type and error envelope

- Successful responses and every error response use
  `Content-Type: application/scim+json`.
- Request bodies sent as `application/scim+json` and `application/json` are
  accepted; a non-JSON body such as `text/plain` is rejected with a SCIM error.
- Errors use the RFC 7644 error document:
  `schemas: ["urn:ietf:params:scim:api:messages:2.0:Error"]`, a string
  `status`, a `detail`, and `scimType` where a keyword applies. The keywords
  used by this surface are `invalidFilter`, `invalidPath`, `invalidSyntax`,
  `invalidValue`, `mutability`, `noTarget`, `tooMany` and `uniqueness`.
- `401` responses carry `WWW-Authenticate: Bearer`. `429` responses carry
  `Retry-After`.

### Authentication and plan gates

- Missing bearer token: `401` `Missing SCIM token` with
  `WWW-Authenticate: Bearer`.
- Invalid bearer token: `401` `Invalid SCIM token` with
  `WWW-Authenticate: Bearer`. Non-ASCII credentials produce the same clean
  `401`, never an uncaught server error.
- `FARNA_CONTROL_SCIM_TOKEN` unset: `501` `SCIM is not configured`.
- An invalid, expired, revoked or rotated OAuth access token: `401`
  `Invalid or expired SCIM access token`.
- `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` missing when SCIM is enabled: `500` with
  the explicit configuration message. A malformed UUID is also `500`.
- Plan without the `scim` entitlement: `402` with the SCIM error envelope
  (`scim is not available on your plan`).

### Filter grammar

The filter parser implements the comparison and logical subset of RFC 7644:

- Operators: `eq`, `ne`, `co`, `sw`, `ew`, `pr`.
- Logical operators `and`, `or`, `not`, with parentheses.
- Attribute names, operators and keywords are case-insensitive.
- User filterable attributes: `userName`, `displayName`, `emails.value`,
  `active`, `externalId`, `id`.
- Group filterable attributes: `displayName`, `externalId`, `id`.
- Filter input is bounded: at most 1024 characters and 16 levels of nesting.
- A malformed filter, an unknown attribute or an unsupported operator returns
  `400` with `scimType: invalidFilter`. A filter is never silently ignored.

`active` in a filter is the effective active state: the global `accounts.active`
flag AND a live membership (not deactivated, not SCIM-deleted). Explicitly
unassigned `displayName`, `emails.value` and `active` attributes do not match
their former fallback values. `emails.value` matches every stored SCIM email
value (case-insensitively, `eq`/`ne`/`co`/`sw`/`ew`/`pr`), falls back to the
account `userName` email only when no email list is stored, and matches nothing
when `emails` is explicitly unassigned.

### Pagination

- `startIndex` is 1-based, default `1`; values below `1` are normalized to `1`.
- `count` defaults to `20` and is clamped to `0` through `100` (never larger
  than `filter.maxResults`). A negative or zero `count` returns an empty page
  with the truthful `totalResults`; values above `100` are clamped to `100`.
- `totalResults` is the exact unpaged count of matching visible resources;
  `itemsPerPage` is the number of resources actually returned in the page.
- SCIM-deleted memberships, service principals and break-glass accounts are
  excluded before paging; a deactivated (`active=false`) membership stays
  listed.
- `sortBy` / `sortOrder` are advertised unsupported and are rejected with `400`
  `invalidValue` when supplied, never silently ignored. `If-Match` and
  `If-None-Match` are likewise advertised unsupported (`etag.supported=false`)
  and are rejected with `412` when supplied.

### PATCH grammar

- Supported operations: `add`, `replace`, `remove`, matched case-insensitively.
- Paths may name a top-level attribute, a sub-attribute (for example
  `name.givenName`), a multi-valued attribute with a value filter (for example
  `members[value eq "<user-id>"]`), or the exact enterprise extension schema
  URN for the whole extension object. Schema URN prefixes are parsed.
- An operation may omit `path` and carry a value object. In an `add` or
  `replace` value object, an `id` equal to the target resource's own id (Okta
  sends it on group updates) is ignored; a different `id`, or `id` as an
  explicit `path`, returns `400` with `scimType: mutability`.
- A `display` on a `members` entry in a PATCH is accepted and ignored.
- Unknown paths return `400` with `scimType: invalidPath`; read-only or required
  attributes targeted by PATCH remove return `400` with `scimType: mutability`.
  An unsupported operation verb returns `400` with
  `scimType: invalidSyntax`. An invalid value returns `400` with
  `scimType: invalidValue`. No path is silently ignored, apart from the
  echoed `id` described above.
- PATCH remove of a writable optional User attribute unassigns it: top-level
  `displayName`, `name`, `emails` and `active` are omitted from the response and
  later reads (a removed `name` sub-attribute renders as `null` within the
  remaining name object) until a later add or replace restores it. Replacing
  `name` with an empty object, a `name` sub-attribute with an empty string, or
  `emails` with an empty list unassigns it the same way. Add on `emails` with
  no stored list sets only the added values; replace or remove of the exact
  extension URN sets or unassigns the extension attributes.
- Group membership supports add, remove by value selector, and replace (the
  Entra form replaces the membership set to match the payload exactly).

### User attributes

Core User attributes that are stored and echoed:

- `userName` (required, server-unique; maps to the account email).
- `name`: `formatted`, `givenName`, `middleName`, `familyName`.
- `displayName` (falls back to the account display name only when never stored;
  an explicit PATCH remove leaves it unassigned and omitted until restored).
- `active` (effective active: global account flag AND live membership; an
  explicit PATCH remove leaves it unassigned without deactivating).
- `emails` (multi-valued: `value`, `type`, `primary`; a primary work email is
  derived from `userName` only when never stored; an explicit PATCH remove
  leaves emails unassigned and omitted until restored).
- `groups` (read-only, computed from team memberships).
- `id`, `externalId`, `meta` (`resourceType`, `created`, `lastModified`,
  `location`; `meta.version` is omitted because ETags are not supported).

Enterprise user extension (`urn:ietf:params:scim:schemas:extension:enterprise:2.0:User`):

- `department`, `division`, `organization`, `employeeNumber`.
- `manager`: `value` is stored and echoed together with `$ref` (the URI of the
  manager User resource, `<public-base-url>/scim/v2/Users/<manager-id>`);
  `displayName` is resolved read-only when the manager is an organisation
  member with a display name of its own (not merely the userName fallback) and
  has not explicitly removed its own `displayName`.

Declared but not stored or not returned, so discovery omits them or marks them
unimplemented: `name.honorificPrefix`, `name.honorificSuffix`, `nickName`,
`profileUrl`, `title`, `userType`, `preferredLanguage`, `locale`, `timezone`,
`phoneNumbers`, and the `display` sub-attribute of emails. Read-only attributes
provided on create or replace are ignored.

Attribute names are case-insensitive on writes (RFC 7643 section 2.1): create,
replace and PATCH accept mixed-case attribute keys - including nested `name`
and `emails` entry keys, extension objects and their attribute keys, and
`members` entry keys - and persist and render canonical attribute-name case.
Attribute values (including `userName`, email addresses and member identifiers)
keep their supplied case.

Group attributes:

- `displayName` (required, server-unique within the organisation).
- `members`: `value` (required), `$ref` and `type` are returned; `display` is
  accepted on writes but neither stored nor returned.
- `externalId` and `meta`. A group's `meta.lastModified` advances when its
  `displayName` changes and when a member is added or removed.

### `externalId` idempotency

`externalId` is persisted per organisation on the org membership (Users) and on
the team (Groups). It is echoed when present, omitted when null, writable
through POST, PUT and PATCH, and filterable on both resources.

- A POST carrying an `externalId` that matches a live resource returns `200`
  with the existing resource, makes no change, and writes no success audit
  event.
- A POST whose `externalId` matches a SCIM-deleted user membership revives that
  membership in place (keeping its role) and returns `201`.
- A POST whose `externalId` matches a visible deactivated (`active=false`)
  membership returns `200` with the existing resource unchanged.
- A POST with a new `externalId` creates a distinct resource and returns `201`.
- A duplicate visible `userName` or `displayName` returns `409` with
  `scimType: uniqueness`.

### Lifecycle

A SCIM User resource is the org membership. Deactivation and SCIM deletion are
distinct states:

- `PATCH active=false` and `PUT` with `active=false` deactivate the membership
  (`deactivated_at` set) and echo `active: false`; the resource stays readable:
  `GET` returns `200` with `active: false`, LIST includes it, and an
  `active eq false` filter matches it while `active eq true` excludes it.
- `PATCH` or `PUT` with `active=true` reactivates a deactivated membership
  (`deactivated_at` cleared).
- `DELETE /scim/v2/Users/{id}` stamps both `deactivated_at` and
  `scim_deleted_at` and returns `204`. The resource is then absent: `GET`
  returns `404` with `scimType: noTarget`, LIST and filters exclude it, and
  `PUT`/`PATCH` by id are `404`. A membership is SCIM-deleted only while both
  markers are set. A repeated DELETE on the still-deactivated membership is an
  idempotent `204` with no mutation and no second success event; if a non-SCIM
  reactivation clears `deactivated_at`, the membership is live again and SCIM
  treats the resource as visible and live again, and a later DELETE re-runs the
  guarded deactivation instead of short-circuiting. While SCIM is operating for
  the organisation that reactivation cannot happen for a SCIM-managed
  membership: the hand-edit lock refuses it by hand, by SSO sign-in and by
  invitation.
- A POST with the same `externalId` or `userName` after a delete revives the
  membership and clears both markers.
- Deactivation and delete are membership-scoped. They never write the
  account-global `accounts.active` flag; the rendered `active` is that global
  flag AND a live membership, so a revive never lifts an operator ban.
- `DELETE /scim/v2/Groups/{id}` removes the group (team) and returns `204`.

### Group member resolution

Every requested group member reference is resolved strictly, and all references
are validated before any mutation:

- The value must be a valid UUID for a live human account whose membership in
  the target organisation is live.
- Service principals and break-glass accounts are rejected.
- A mixed valid/invalid request adds no members and returns `400` with
  `scimType: invalidValue`.
- Duplicates are collapsed in first-seen order.
- A new team membership is created with the role `viewer`; the role is never
  taken from the IdP payload.
- Responses echo only persisted members.

## Lifecycle and deprovisioning policy

In plain terms:

- **Deactivate** (`active=false`) revokes the person's organisation membership
  access without SCIM-deleting the resource: the account record and membership
  row are kept (`deactivated_at` set), the person cannot use the organisation,
  and SCIM still reads the resource with `active=false` and lists it. Every
  live API key owned by the person in the organisation is revoked in the same
  transaction with the `account_decommissioned` reason, tying the revocation to
  the identity-provider deprovisioning event.
- **Delete** removes the SCIM resource: the membership row is kept and both
  `deactivated_at` and `scim_deleted_at` are set, so the person loses access
  and disappears from SCIM reads and lists (`GET` returns `404`). Live API keys
  owned by the person in the organisation are revoked with
  `account_decommissioned` in the same transaction.
- **Reactivate** (`active=true`) restores a deactivated membership. Because the
  membership row is kept rather than hard-deleted, an IdP delete-then-recreate
  is reversible: a POST with the same `externalId` or `userName` revives the
  membership and clears both markers.
- **Sign-in.** SCIM-created accounts are created with `auth_provider="scim"` and
  no local password (`password_hash` is null), so a password login on a
  SCIM-created account is refused. A reactivated user follows the normal
  sign-in path for that account.
- **Operator ban.** `accounts.active` is the operator-only global account ban.
  SCIM never writes it. If an operator has banned an account, a SCIM
  deactivation, deletion, re-create or reactivation does not clear that ban.
- **Break-glass accounts.** SCIM never reads, lists, modifies, deactivates or
  deletes a break-glass account. A break-glass account is excluded from SCIM
  reads and lists (it returns `404`); a mutation attempting to target one is
  refused without disclosing its protected status; a create collision on an
  existing break-glass account returns the same generic `409` as an ordinary
  existing account and changes nothing. Service principals are not SCIM
  resources either and return `404`.
- **Last-admin guard.** A SCIM deactivation, delete or replace that would leave
  the organisation with no active admin is refused `409` and changes nothing.
  If the guard cannot be evaluated the response is `503`. Because SCIM has no
  per-user identity, deactivation resolves the caller to the organisation's
  first active non-break-glass admin only because the underlying SECURITY
  DEFINER needs a real caller account; the audit actor is a machine principal,
  never that resolved admin. If no active non-break-glass admin exists the
  request is refused `409`.
- **What SCIM can never do:**
  - it can never read, address or change a break-glass account (it returns
    `404`/refuses with no disclosure);
  - it can never write the global `accounts.active` flag, so it can never ban
    or unban an account globally;
  - it can never change a user's organisation role (a SCIM-created user defaults
    to the `runner` grant, and a PATCH/PUT role update is intentionally not
    wired);
  - it can never serve more than the one configured organisation, and per-tenant
    tokens are not built.

## Request audit and correlation

Every authenticated SCIM response with status `400` or above is recorded in the
organisation audit log with the request's correlation id (`request_id`, also
returned as the `X-Request-ID` response header). This includes an authenticated
`429` from the SCIM request ceiling. A route that already wrote its own
resource-specific event (for example a failed `scim_user_created` or
`scim_user_updated`) is not duplicated by the middleware; otherwise an unknown
path (including `/Bulk`), wrong method, malformed body, or refusal without a
resource target writes one `scim_request_rejected` event on the `scim` channel
with `outcome: "error"` and the HTTP status in the payload.

The guarantee is deliberately exact: it covers responses produced after
authentication succeeds. Requests refused before authentication succeeds are not
attributed to an organisation and are not audited by this path: a missing or
invalid bearer, a failed-auth lockout (which is keyed to the invalid credential),
and a configuration-store read failure that fails closed with `503`.

## Rejected changes and possibly wrong memberships

SCIM is push only. If a create, update or delete fails, your identity provider
may never send that change again, and a later successful sync does not prove it
did. A person can then keep access that was removed in the directory.

Farna Control records every `POST`, `PUT`, `PATCH` or `DELETE` on a User or
Group that carried the valid SCIM token and was answered with an error. Org
admins see the warning at the top of the Users
page (`/admin/users`), or through
`GET /api/v1/admin/scim/rejected-writes`. They also get an in-app notification
whenever no earlier one of these is still unexpired and undismissed, so dismissing
it means the next failure notifies again. To check a warning:

1. Open the named user or group in your identity provider.
2. Compare its members (or the user's status and groups) with Farna Control.
3. Fix any difference, then mark the warning as checked. Only an admin clears it.

Throttled requests, and requests refused because SCIM is not included in your
plan, do not name each user or group. They raise one warning for the whole
organisation, so check all memberships. After it is written, further such refusals
are only written to the server log for a minute. If you mark that warning as
checked within that minute, a refusal that follows can be missing from the list.

**An empty list is not proof that you are in sync.** Nothing is recorded for:

- a change your identity provider never sends;
- a request stopped before it reaches Farna Control, by a proxy or an outage;
- a request refused during shutdown, by a request timeout or by a size limit;
- a connection the provider drops before Farna Control answers;
- any failure while the database is unreachable or too slow to save the warning;
- a request that fails authentication, including when
  `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` is missing or invalid.

No automatic resync method has been verified against a live identity provider.

### What a warning stores

A warning can hold personal data: the `userName` (often an email address),
`externalId` and `displayName` from the request. It never holds the token or the
request body. An open warning is kept until an admin checks it. A checked warning
is deleted 90 days later. Warnings are included in the organisation data export
and deleted with the organisation. Deactivating or deleting a user over SCIM does
not remove them sooner.

## Directory membership checks

A report-only directory membership check is drafted alongside SCIM. An admin
connects a read-only Okta or Microsoft Entra directory credential, links teams
explicitly to directory groups, and runs an on-demand check that reports
differences without changing a team, a membership or an account. It is slice 1:
scheduled checks, alerts and opt-in automatic removal are later slices and are
not built, and the check is not verified against real Okta or Microsoft Entra
tenants. See [directory-checks.md](directory-checks.md).

## Non-goals

The following RFC 7644 capabilities are deliberately not implemented and are
advertised as unsupported in `ServiceProviderConfig`:

| Capability | Status |
|---|---|
| Bulk operations (`/Bulk`) | Not implemented; `bulk.supported` is `false`. |
| Sorting (`sortBy`, `sortOrder`) | Not implemented; `sort.supported` is `false` and supplied sorting parameters return `400 invalidValue`. |
| ETag and conditional requests (`If-Match`, `If-None-Match`, `meta.version`) | Not implemented; `etag.supported` is `false`, no `meta.version` is emitted, and conditional request headers return `412`. |
| `/Me` authenticated-subject alias | Not implemented; SCIM authenticates as an organisation-scoped machine principal. |
| `POST /.search` | Authenticated and returns `501 Not Implemented` in the SCIM error envelope; filtering remains available only through GET query parameters. |
| Password change | Not implemented; `changePassword.supported` is `false` and SCIM never writes a local password. |
| Per-tenant tokens | Not built in this single-organisation Beta scope; one shared boot-configured bearer targets one configured organisation. |

## Known gaps

The four supported-subset gaps previously recorded in the conformance matrix
(secondary stored email filtering, `manager.$ref`, mixed-case write attribute
keys, and the native single-port SPA fallback for `/scim`) are closed and their
matrix rows are implemented. The conformance matrix still records deliberate
non-goals (bulk, sorting, ETag, `/Me`, `/.search`, password change and
per-tenant tokens) and the unimplemented RFC 7643 attributes listed above; this
is a supported subset, not full protocol coverage. The surface remains disabled
by default and is not offered until the pending live Okta and Microsoft Entra
conformance runs pass.

## Conformance status

Partial live recordings of Okta and Microsoft Entra traffic exist under
[evidence/](evidence/), but no conformance run has passed: every criterion in
[baseline.md](baseline.md) is still **blocked**. The IdP setup guides
([okta-setup.md](okta-setup.md) and [entra-setup.md](entra-setup.md)) remain
drafts. Do not
present SCIM as validated or available until those runs pass and the external
claim flip is approved.
