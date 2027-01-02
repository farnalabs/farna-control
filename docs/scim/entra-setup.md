# Microsoft Entra SCIM 2.0 setup guide (DRAFT)

> **Status: DRAFT. Partly checked, not validated.** A live Entra tenant drove
> the connection test and user create, update, deactivate, reactivate, delete and
> recreate on 2026-12-27 and 2026-12-28 (see the
> [evidence manifest](evidence/2026-12-27-entra/evidence-manifest.md)). Groups
> are **untested**: the free Entra plan cannot assign groups to an application.
> Portal labels were not recorded. Any step marked **verify in the FAR-3239 run**
> is still unconfirmed. SCIM is disabled by default and planned for Beta; see
> [provisioning.md](provisioning.md).

This guide walks an operator through configuring Microsoft Entra ID (Azure AD)
SCIM 2.0 provisioning against a self-hosted Farna Control install. Routes,
payloads and limits come from the code and the
[conformance matrix](conformance-matrix.md); the Entra portal labels and flow
are deliberately marked for confirmation because they have not been observed
yet.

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
- A Microsoft Entra tenant with an enterprise application using the
  **non-gallery** provisioning connector.
- A user and a group in scope so a full add, update and remove cycle is
  possible.

## 1. Confirm discovery before configuring Entra

In the recorded run Entra checked the connection with a filtered `GET /Users`
for a user that does not exist, and never requested the discovery endpoints.
They are still worth checking yourself. With SCIM enabled and the token exported as
`FARNA_CONTROL_SCIM_TOKEN`, confirm each document responds with the bearer
token:

```bash
curl -i -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  -H "Accept: application/scim+json" \
  "https://<your-install>/scim/v2/ServiceProviderConfig"

curl -i -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  "https://<your-install>/scim/v2/Schemas"

curl -i -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  "https://<your-install>/scim/v2/ResourceTypes"
```

Expected for each:

- `GET /scim/v2/ServiceProviderConfig`: `200` with a SCIM
  `ServiceProviderConfig` document advertising `patch.supported` true,
  `filter.supported` true and `maxResults` 100, and marking `bulk`, `sort`,
  `etag` and `changePassword` false.
- `GET /scim/v2/Schemas`: `200` with a SCIM `ListResponse` whose `Resources`
  include the User schema (`urn:ietf:params:scim:schemas:core:2.0:User`) and the
  Group schema (`urn:ietf:params:scim:schemas:core:2.0:Group`), each with its
  `id` and `attributes`, including `externalId`.
- `GET /scim/v2/ResourceTypes`: `200` with a SCIM `ListResponse` describing
  User and Group, including their endpoints `/Users` and `/Groups`.

Without a token each endpoint returns `401` with a SCIM error document and
`WWW-Authenticate: Bearer`; discovery is not anonymous and does not use a
browser session.

You can also probe a filter, which is the shape Entra's connection test uses:

```bash
curl -i -H "Authorization: Bearer $FARNA_CONTROL_SCIM_TOKEN" \
  "https://<your-install>/scim/v2/Users?filter=userName%20eq%20%22nobody@example.test%22"
```

Expected: `200` with a `ListResponse` (empty `Resources` is fine for a probe).
A malformed or unsupported filter returns `400` with `scimType: invalidFilter`.

## 2. Configure the Entra enterprise application

1. In the Entra portal, create an enterprise application using the
   **non-gallery** provisioning connector. **Verify in the FAR-3239 run:** the
   exact gallery/non-gallery label and creation path in the current portal.
2. Open the application's Provisioning settings and set the provisioning mode
   to Automatic. **Verify in the FAR-3239 run:** the exact mode label.
3. Under Admin Credentials, set:
   - **Tenant URL**: `<install-url>` with the SCIM path `/scim/v2`. The
     capture README records the Entra tenant URL shape as
     `<install-url>?tenantId=<anything>`; the `tenantId` value there is a
     placeholder for the capture, never a real tenant id or a secret, and must
     not be written into a fixture or repository file.
   - **Secret Token**: the same `FARNA_CONTROL_SCIM_TOKEN` bearer token.
   **Verify in the FAR-3239 run:** the exact Entra field labels, whether the
   portal shows a separate SCIM base URL, how Entra composes the `/scim/v2`
   path with the tenant URL, and the tenant URL shape Entra actually sends.
4. Save the credentials and run **Test Connection**.
   - Expected: **Test Connection** succeeds. It sends
     `GET /scim/v2/Users?filter=userName eq "<random uuid>"`, which answers
     `200` with an empty list (observed). No discovery request was seen.
   - **Verify in the FAR-3239 run:** the exact Test Connection button and
     result dialog.

## 3. Authentication and token behaviour

- Every request carries `Authorization: Bearer <token>`, the shared
  `FARNA_CONTROL_SCIM_TOKEN` for this single-organisation install.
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
- The default request ceiling is 60 requests per 60 seconds, keyed by a digest
  of a static bearer token (an OAuth access token is keyed by client id and
  secret generation instead). The front door has its own SCIM rate limit (nginx:
  50 requests per second, burst 100; Caddy: 3000 events per minute) and a 2 MB
  body cap, separate from the API.
- The surface is public through the shipped front door with no mandatory CIDR
  allowlist. Authentication is the bearer token, not network position.

## 4. Attribute mappings

Map Entra attributes to the attributes the server actually implements.

Supported core User attributes:

- `userName` (required; maps to the account email; server-unique).
- `name.givenName`, `name.familyName`, `name.formatted`, `name.middleName`.
- `displayName`.
- `emails` (`value`, `type`, `primary`).
- `active` (effective active: global account flag AND live membership).
- `externalId` (whatever Entra maps to it; persisted per organisation).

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

- **`externalId` idempotency.** Map a stable Entra identifier to `externalId`.
  A repeated create carrying the same `externalId` returns `200` with the
  existing visible resource; a re-create after a delete revives the SCIM-deleted
  membership with `201` rather than a permanent conflict.
- **Default `externalId` mapping.** In the recorded run `externalId` carried
  `mailNickname`, not the directory object id. Change the mapping if you need
  an identifier that survives a nickname change.
- **Unique identifier.** Entra matched users with `userName eq` (observed).
  `userName` and `externalId` are both filterable
  (`userName eq`, `externalId eq`, `id eq`). **Verify in the FAR-3239 run:**
  which matching/identifier setting the Entra provisioning UI exposes for this
  application and what it emits.
- **Role is not managed by SCIM.** A SCIM-created user receives the `runner`
  organisation grant. A role update through PATCH or PUT is intentionally not
  wired.
- **No local password.** SCIM never writes a local password
  (`changePassword.supported` is false). SCIM-created accounts have no local
  password.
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

## 5. PATCH forms Entra sends

Entra sends a capitalised `Replace` operation; the server accepts `add`,
`replace` and `remove` in any letter case.

Deactivate:

```json
{
  "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
  "Operations": [{"op": "Replace", "path": "active", "value": "False"}]
}
```

Entra sends the value as the string `"False"` (observed). Expected: `200`; a
following `GET` shows `active` false. Reactivate with `"value": "True"`; expected `200` and a following `GET` shows `active` true. A
revival never lifts an operator-level ban.

A soft delete in Entra arrives as one PATCH that sets `active` to `"False"` and
prefixes `userName` with an object id. A permanent delete arrives as `DELETE`
(`204`), and provisioning the same person again is a `POST` that answers `201`
with the **same resource `id`** as before the delete (all observed).

Group member replacement (Entra form, not yet observed): a PATCH with
`{"op": "replace", "path": "members", "value": [{"value": "<user-id>"}]}`
replaces the membership set exactly, adding and removing to match the payload.
A following `GET /scim/v2/Groups/{id}` lists the resulting members. Every
member reference must be a live human user in the target organisation and must
not be a break-glass account or a service principal; a mixed valid/invalid
request changes nothing and returns `400` with `scimType: invalidValue`. A new
team membership receives the role `viewer`; the role is never taken from the
Entra payload.

An unsupported PATCH path returns `400` with `scimType: invalidPath`, an
unsupported verb returns `400` with `scimType: invalidSyntax`, and an invalid
value returns `400` with `scimType: invalidValue`.

## 6. Filters Entra sends

Entra uses filters on user and group lookups:

- `userName eq "<email>"`
- `displayName eq "<group name>"`
- `id eq "<uuid>"`
- `externalId eq "<idp-object-id>"`

All return `200` with the correctly filtered resources when supported. An
unsupported filter returns `400` with `scimType: invalidFilter` and no resource
data. Filter input is bounded to 1024 characters and 16 levels of nesting.

## 7. Group provisioning

1. Enable group provisioning for the application's scope. **Verify in the
   FAR-3239 run:** the exact Entra label for group provisioning and the
   attribute-mapping rows it creates by default.
2. A group create arrives as `POST /scim/v2/Groups` with a `displayName`. It
   maps to one Farna Control team in the target organisation. A duplicate live
   `displayName` returns `409` with `scimType: uniqueness`.
3. A group member add or a full member replacement arrives through `PATCH`
   (see section 5). A group member remove uses a value selector
   (`members[value eq "<user-id>"]`) or the replacement form.
4. `DELETE /scim/v2/Groups/{group_id}` removes the team and returns `204`.

## 8. Full-cycle validation and evidence

The acceptance contract's Entra full cycle (AC2) covers:

1. `GET /scim/v2/ServiceProviderConfig` returns `200`.
2. `GET /scim/v2/Schemas` returns `200` with a `ListResponse` containing the
   User and Group schemas with `id` and `attributes`.
3. `GET /scim/v2/ResourceTypes` returns `200` with a `ListResponse` describing
   User and Group, including `/Users` and `/Groups`.
4. **Test Connection** succeeds with only `2xx` responses in the capture.
5. A test user is created, updated, deactivated and deleted with the lifecycle
   truth above, and a test group is created with a member added and removed.
6. Entra reports the provisioning job as successful for the test user and
   group.

Record the capture with the harness (see
[`docs/scim/README.md`](README.md) and `scripts/scim_conformance/README.md`):

```bash
python3 scripts/scim_conformance capture \
  --base-url "$BASE_URL" \
  --token-env FARNA_CONTROL_SCIM_TOKEN \
  --scenario entra-full-cycle \
  --tenant entra-dev \
  --build-sha "$(git rev-parse HEAD)" \
  --out docs/scim/evidence/<date>-entra/entra-full-cycle.json
```

Also record the Entra provisioning log export and a screenshot or text export
of the successful Test Connection. Never add the bearer token, a cookie, a
client secret or a real tenant id to a fixture or a repository file; use the
short tenant label `entra-dev` in provenance.

## Verify in the FAR-3239 run

Still unconfirmed against the real Entra tenant:

- Every Entra portal label, menu path and step in sections 2 to 7.
- The exact Tenant URL shape and the Secret Token field label. No recorded
  request carried a `tenantId` query parameter.
- The Entra attribute mappings the portal creates by default, beyond the
  `externalId` value noted above.
- Group provisioning, member add and member replacement (needs a paid plan).
- Whether any Entra flow requests the discovery endpoints.
- The Entra provisioning log format.
- The criteria in [baseline.md](baseline.md), all still **blocked**.
