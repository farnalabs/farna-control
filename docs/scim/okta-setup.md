# Okta SCIM 2.0 setup guide (DRAFT)

> **Status: DRAFT. Partly checked, not validated.** A live Okta tenant drove
> user create, update, deactivate and reactivate and group create on 2026-12-27
> (see the [evidence manifest](evidence/2026-12-27-okta/evidence-manifest.md)).
> Group membership updates failed then; the live re-run on 2026-12-28 passed,
> and member removal, group rename and group delete were observed (see the
> [second manifest](evidence/2026-12-28-okta/evidence-manifest.md)). Adding a new
> member by `PATCH` has not been observed. A removal
> made while pushes are failing may never be re-sent (FAR-3656, section 6).
> Console labels and menu paths were not recorded. Any step marked **verify in
> the FAR-3239 run** is still unconfirmed. SCIM is disabled by default and
> planned for Beta; see [provisioning.md](provisioning.md).

This guide walks an operator through configuring Okta SCIM 2.0 provisioning
against a self-hosted Farna Control install. Routes, payloads and limits come
from the code and the [conformance matrix](conformance-matrix.md); the Okta UI
labels and flow are deliberately marked for confirmation because they have not
been observed yet.

## 0. Prerequisites

To authenticate with OAuth 2.0 client credentials instead of the static token,
see [oauth-client-credentials.md](oauth-client-credentials.md) (not yet
verified against a real tenant).

- A self-hosted Farna Control install reachable at a stable HTTPS URL through
  the shipped front door. The [acceptance contract](acceptance-contract.md)
  records PostgreSQL 17.11 and a recorded build SHA as part of the environment.
- SCIM enabled with a strong token and an explicit target organisation:

  ```text
  FARNA_CONTROL_SCIM_ENABLED=true
  FARNA_CONTROL_SCIM_TOKEN=<at least 32 random characters>
  FARNA_CONTROL_SCIM_DEFAULT_ORG_ID=<uuid of the target organisation>
  ```

  See [provisioning.md](provisioning.md) for the enabling checks, token
  strength rule, rotation procedure and plan entitlement. Do not enable SCIM in
  production before FAR-3239 passes.
- A Team plan whose `identity` entitlement grants the `scim` feature flag.
- At least one active admin and one break-glass account in the target
  organisation, so the break-glass and last-admin checks are meaningful.
- An Okta developer tenant (integration developer account) with permission to
  create a SCIM 2.0 app and run provisioning operations.
- An operator who can press the Okta actions recorded in the README
  (provision, deactivate, reactivate, delete) and export the Okta provisioning
  log.

## 1. Confirm the server is reachable before opening Okta

With SCIM enabled and the token exported in your shell as
`FARNA_CONTROL_SCIM_TOKEN`, confirm discovery responds with the bearer token:

```bash
curl -i -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  -H "Accept: application/scim+json" \
  "https://<your-install>/scim/v2/ServiceProviderConfig"
```

Expected: `200`, `Content-Type: application/scim+json`, and a capability
document with `patch.supported` true, `filter.supported` true and
`maxResults` 100. Without a token the same URL returns `401` with a SCIM error
document and `WWW-Authenticate: Bearer`.

Check the two other discovery documents too:

```bash
curl -s -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  "https://<your-install>/scim/v2/Schemas"
curl -s -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  "https://<your-install>/scim/v2/ResourceTypes"
```

Expected: both return a SCIM `ListResponse` (`200`). `/Schemas` lists the User,
Group and enterprise user extension schemas; `/ResourceTypes` lists User
(`/Users`) and Group (`/Groups`).

## 2. Configure the Okta SCIM 2.0 app

1. In the Okta admin console, create or open a **SCIM 2.0** app integration
   for the target application. **Verify in the FAR-3239 run:** the exact menu
   path and app template label in the current Okta admin console.
2. Set the SCIM connection:
   - Base URL: `https://<your-install>`
   - Base path / SCIM path: `/scim/v2`
   - Authentication: bearer token, using the current
     `FARNA_CONTROL_SCIM_TOKEN`.

   The README records this shape as "base URL `<install-url>` and base path
   `/scim/v2`, authenticating with the bearer token". **Verify in the FAR-3239
   run:** the exact field labels Okta shows for the base URL, path and API
   token, and whether Okta displays or appends the path for you.
3. Enable API provisioning for the app so Okta can push users and groups.
   **Verify in the FAR-3239 run:** the exact toggle label and the
   create/update/delete capability checkboxes Okta presents.
4. Confirm Okta's connection test (if the console offers one) uses the bearer
   token and never a browser session. **Verify in the FAR-3239 run:** the
   console's connection test result.

## 3. Authentication and token behaviour

- Every SCIM request carries `Authorization: Bearer <token>`. The token is the
  shared `FARNA_CONTROL_SCIM_TOKEN`, shared by all Okta operations on this
  install.
- The token is hot-reloadable and durable through the admin runtime-config API
  or UI: a strong override is encrypted and persisted in the deployment-wide
  store, rotates it without a restart across processes/replicas (new token
  accepted, old refused) within a bounded 5-second in-process refresh window,
  and survives a restart. Clearing reverts to the
  boot-time environment token; update the environment value too for a permanent
  rotation. See [provisioning.md](provisioning.md) and
  [`docs/configuration-reference.md`](../configuration-reference.md).
- A missing or invalid token returns `401` with `WWW-Authenticate: Bearer` and
  a SCIM error document. Repeated authentication failures trigger the
  per-identity lockout and a `429` with `Retry-After`; a request presenting the
  configured token bypasses the failed-auth lockout but still consumes the
  request ceiling.
- The request ceiling is 60 requests per 60 seconds by default, keyed by a
  digest of a static bearer token (an OAuth access token is keyed by client id
  and secret generation instead). The front door also has its own SCIM rate limit
  (nginx: 50 requests per second, burst 100; Caddy: 3000 events per minute) and
  a 2 MB body cap. An ordinary full cycle sits well below both.
- The SCIM surface is not anonymous: discovery endpoints require the token.

## 4. Attribute mappings

Map Okta profile attributes to the attributes the server actually implements.
Anything not listed is ignored (read-only attributes) or rejected on PATCH.

Supported core User attributes:

- `userName` (required; maps to the account email; server-unique).
- `name.givenName`, `name.familyName`, `name.formatted`, `name.middleName`.
- `displayName`.
- `emails` (`value`, `type`, `primary`).
- `active` (effective active: global account flag AND live membership).
- `externalId` (the IdP identifier; persisted per organisation).

Supported enterprise user extension attributes
(`urn:ietf:params:scim:schemas:extension:enterprise:2.0:User`):

- `department`, `division`, `organization`, `employeeNumber`.
- `manager.value` and `manager.$ref` (the URI of the manager User resource,
  echoed whenever a manager value is stored); a resolved `manager.displayName`
  is returned only when the manager is an organisation member with a display
  name of its own (not merely the userName fallback).
  `manager.$ref` is also accepted on write as a User resource URI.

Not stored or not returned (do not map them and rely on them):
`honorificPrefix`, `honorificSuffix`, `nickName`, `profileUrl`, `title`,
`userType`, `preferredLanguage`, `locale`, `timezone`, `phoneNumbers`, and the
`display` sub-attribute of emails.

Mapping notes:

- **`externalId` is the create idempotency key.** Map a stable Okta identifier
  (for example the Okta user id) to `externalId`. A repeated create with the
  same `externalId` returns the existing visible resource (`200`) instead of
  duplicating it; a re-create after a delete revives the SCIM-deleted membership
  (`201`) instead of a permanent conflict.
- **Unique identifier field.** Use `userName` or `externalId` as Okta's unique
  identifier, since both are filterable (`userName eq ...`,
  `externalId eq ...`). **Verify in the FAR-3239 run:** which
  unique-identifier option Okta exposes for this app and which one the
  conformance fixture records.
- **Role is not managed by SCIM.** A SCIM-created user receives the `runner`
  organisation grant. A role update through PATCH or PUT is intentionally not
  wired; mapping an Okta role attribute does not change the Farna Control role.
- **No local password.** SCIM-created accounts have no local password and
  authenticate through the normal sign-in path configured for the account.
- **Secondary emails.** `emails.value` matches every stored SCIM email value
  (case-insensitively), so a provisioned secondary address is filterable. It
  falls back to the account `userName` email only when no email list is stored,
  and matches nothing when emails is explicitly unassigned.
- **Attribute key case.** Attribute names are matched case-insensitively, and a
  mixed-case write payload is accepted and persisted and rendered in canonical
  attribute-name case (including nested `name` and `emails` entry keys and
  extension attributes); attribute values keep their supplied case.
- **`manager.$ref` is echoed.** The manager echoes `value` plus `$ref` (the URI
  of the manager User resource `<public-base-url>/scim/v2/Users/<manager-id>`);
  `displayName` is resolved only when the manager is an organisation member,
  has a display name of its own (not merely the userName fallback), and has not
  explicitly removed its displayName.

## 5. Verification request shapes and expected responses

The following shapes are the ones the acceptance contract records for the Okta
full cycle. Use them to check the app mapping and the server contract.

Create a user (`POST /scim/v2/Users`):

```json
{
  "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
  "userName": "alice@example.test",
  "externalId": "okta-0001",
  "active": true,
  "name": {"givenName": "Alice", "familyName": "Example"},
  "emails": [{"value": "alice@example.test", "type": "work", "primary": true}]
}
```

Expected: `201`, `Content-Type: application/scim+json`, `active` true. A
repeated POST with the same `externalId` returns `200` with the existing
resource.

Deactivate (`PATCH /scim/v2/Users/{id}`). Okta sends a `replace` with no `path`
(observed):

```json
{
  "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
  "Operations": [{"op": "replace", "value": {"active": false}}]
}
```

Expected: `200`; a following `GET` returns `200` with `active` false and the
user stays in `GET /Users`; an `active eq true` filter excludes the user while
`active eq false` matches it.

Reactivate the same way with `"active": true`. Expected: `200`; a following
`GET` shows `active` true. A revival never lifts an operator-level ban.

Delete (`DELETE /scim/v2/Users/{id}`). Okta deactivates users and does not send
this (operator-reported), so a user removed in Okta stays visible and inactive.
If another client sends it, expected: `204`; a following `GET` by id
returns `404` with a SCIM error envelope and the user is absent from lists. A
repeated DELETE is an idempotent `204`.

Filters Okta uses (all return `200` with the matching resource or resources):

- `userName eq "<email>"`
- `displayName eq "<group name>"`
- `id eq "<uuid>"`
- `externalId eq "<idp-object-id>"`

An unsupported filter returns `400` with `scimType: invalidFilter` and no
resource data.

Okta profile update: Okta sends the whole user with `PUT /scim/v2/Users/{id}`
(observed). For PATCH requests (`add`, `replace` or `remove`, case-insensitive)
every attribute name is resolved against the schema; an unknown path returns `400` with `scimType: invalidPath`, and an
unsupported verb returns `400` with `scimType: invalidSyntax`.

## 6. Group push

1. Enable group push / group provisioning for the Okta groups that should
   sync. **Verify in the FAR-3239 run:** the exact Okta label, the group push
   configuration path and the UI for selecting pushed groups.
2. Okta creates a group with `POST /scim/v2/Groups` and a `displayName`. That
   group maps to one Farna Control team in the target organisation. A duplicate
   live `displayName` returns `409` with `scimType: uniqueness`.
3. Okta sends the members on the create, then a member `PATCH` whose entries
   carry `display`, and a path-less `replace` echoing the group's own `id`
   (observed). Builds without PR #4835 answered both with `400`; the live re-run
   on 2026-12-28 got `200` for both. Both live `add` requests named users who
   were already members, so adding a new member by `PATCH` has **not** been
   observed against real Okta. Okta removes a member with the value
   selector below and renames a group with the same path-less `replace`
   (observed). The PATCH forms the server accepts:
   - Add: `{"op": "add", "path": "members", "value": [{"value": "<user-id>"}]}`
   - Remove by value selector:
     `{"op": "remove", "path": "members[value eq \"<user-id>\"]"}`
4. Every member reference must be a live human user in the target organisation
   and must not be a break-glass account or a service principal. All references
   are validated before any change; a mixed valid/invalid request changes
   nothing and returns `400` with `scimType: invalidValue`.
5. New group members receive the team role `viewer`. The role is never taken
   from the Okta payload.
6. Group membership is org-scoped: one SCIM group maps to one team, with no
   fan-out to multiple teams.
7. `DELETE /scim/v2/Groups/{group_id}` removes the team and returns `204`
   (observed from Okta).
8. A group's `meta.lastModified` advances when a member is added or removed
   through `PATCH` (FAR-3658), as it does on a rename; adding a member who is
   already present changes nothing and leaves the timestamp unchanged.

Known gap, observed against a live tenant:

- **Check membership after a failed push (FAR-3656).** A member removed in Okta
  while pushes were failing was not re-sent by "Retry All Groups", and stayed in
  the Farna Control group until added and removed again in Okta
  (operator-reported). Okta's "Push Now" has not been tested. After any failed
  push, compare the team's members with the Okta group.

## 7. Record the conformance evidence

After the tenant is available, the FAR-3239 run records a live Okta full cycle
using the harness (see [`docs/scim/README.md`](README.md) and
`scripts/scim_conformance/README.md`):

```bash
python3 scripts/scim_conformance capture \
  --base-url "$BASE_URL" \
  --token-env FARNA_CONTROL_SCIM_TOKEN \
  --scenario okta-full-cycle \
  --tenant okta-dev \
  --build-sha "$(git rev-parse HEAD)" \
  --out docs/scim/evidence/<date>-okta/okta-full-cycle.json
```

The run also records the Okta provisioning log export and the fixture
provenance. Never add the bearer token, a cookie, a client secret or a real
tenant id to a fixture or a repository file.

## Verify in the FAR-3239 run

Still unconfirmed against the real Okta tenant:

- Every Okta admin console label, menu path and step in sections 2 and 6.
- The Okta unique-identifier option and the attribute mapping UI. The recording
  shows only that Okta looks users up with `userName eq` and sends its user id as
  `externalId`.
- Adding a new member to an already pushed group by `PATCH`.
- Whether Okta's "Push Now" re-sends a removal that failed to push (FAR-3656).
- The Okta provisioning log format.
- The criteria in [baseline.md](baseline.md), all still **blocked**.
