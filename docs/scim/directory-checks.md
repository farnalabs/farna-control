# Directory membership checks (DRAFT)

> **Status: DRAFT. Report-only slice 1, not verified against real Okta or
> Microsoft Entra tenants.** SCIM 2.0 provisioning is disabled by default and
> planned for Beta, and this check sits behind the same `scim` plan
> entitlement. This guide records the behaviour built on this branch for
> review; it is not a launch statement.

The directory membership check compares the members of an organisation's teams
with the members of the Okta or Microsoft Entra groups an admin links them to.
A check only reports differences: it never changes a team, a membership or an
account.

Related documents:

- [provisioning.md](provisioning.md): the SCIM 2.0 provisioning operator guide.
- [okta-setup.md](okta-setup.md) and [entra-setup.md](entra-setup.md): the SCIM
  provisioning app setup guides.
- [README.md](README.md): the SCIM documentation index.

## What it is and what it is not

A check:

- reads the directory with a read-only credential an admin saves for the
  organisation (Okta or Microsoft Entra);
- compares every team an admin has linked to one or more directory groups with
  the members of those groups;
- stores a report of findings in `directory_check_runs`, which an admin reads
  through the admin API or the panel on `/admin/users`.

A check does not:

- change any team, team membership or account. There is no automatic removal
  in this slice; automatic removal is a later slice and is not built;
- run on a schedule or raise alerts. A check runs only when an admin starts
  one; scheduled checks and alerts are later slices and are not built;
- guess a team-to-group mapping. Teams are never matched to directory groups
  by name; only an explicit admin link counts;
- detect app-unassigned users. The check sees the directory users and group
  members returned by the registered read-only application and has no view of
  identity-provider application assignments.

## Access and gating

Every route requires the `scim` plan feature. Reads need the admin permission
`directory_check.read`; writes need `directory_check.manage`. Both permissions
are granted to the `admin` role, so an operator receives 403 and a plan without
`scim` receives 402.

## Admin API

Base path: `/api/v1/admin/directory-check`.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| GET | `/connection` | `directory_check.read` | Read the saved connection settings; never returns the credential. Returns `configured: false` when none is saved. |
| PUT | `/connection` | `directory_check.manage` | Save or update the connection. Omit `credential` to keep the stored one when the provider, address and client id are unchanged. |
| DELETE | `/connection` | `directory_check.manage` | Delete the connection and every group link. 404 when none is saved. |
| GET | `/group-links` | `directory_check.read` | List the team-to-group links. |
| PUT | `/group-links` | `directory_check.manage` | Replace the whole link set (at most 200). |
| GET | `/runs/latest` | `directory_check.read` | Read the latest run, or `{"run": null}` when there has been none. Also marks a stale run failed and purges expired runs. |
| POST | `/runs` | `directory_check.manage` | Queue an on-demand check (202). 409 until a connection and at least one link exist, or while a check is already running. |

The admin panel on `/admin/users` (`DirectoryCheckPanel.vue`) uses these routes
and hides itself when the organisation is not entitled (`scim`) or the caller
is not an admin.

### Connection request

Okta:

```json
{
  "provider": "okta",
  "domain": "<your-okta-host>.okta.com",
  "client_id": "<client-id>",
  "key_id": "<optional-key-id>",
  "credential": "<unencrypted RSA private key in PEM format>",
  "match_attribute": "id"
}
```

Microsoft Entra:

```json
{
  "provider": "entra",
  "tenant_id": "<tenant-uuid>",
  "client_id": "<client-id>",
  "credential": "<client-secret>",
  "match_attribute": "mail_nickname"
}
```

The response echoes `provider`, `domain` (Okta), `tenant_id` (Entra),
`client_id`, `key_id`, `match_attribute` and `updated_at`, plus
`configured: true`. It never contains `credential`.

## Connect Okta

The Okta connection uses an API service app with OAuth `private_key_jwt`.

1. In Okta, create an API service app and grant it the scopes `okta.users.read`
   and `okta.groups.read`.
2. Register the public part of an RSA key pair on the app, keeping the private
   key to paste into Farna Control.
3. Save the connection with the organisation's Okta host name (the host name
   only, ending in `.okta.com`, `.oktapreview.com` or `.okta-emea.com`), the
   client id, the optional key id (`kid`) and the RSA private key in PEM format
   (unencrypted).

What the check sends: `POST https://<okta-host>/oauth2/v1/token` with
`grant_type=client_credentials`, the `okta.users.read okta.groups.read` scope
and a signed `client_assertion` JWT (RS256; `iss` and `sub` equal to the client
id, `aud` equal to the token URL, a `kid` header only when a key id was saved).
It then reads every page of `GET /api/v1/users`, the same listing filtered by
`status eq "DEPROVISIONED"`, and `GET /api/v1/groups/{group_id}/users` for each
linked group.

Okta statuses: `SUSPENDED` and `DEPROVISIONED` count as disabled; `STAGED`,
`PROVISIONED`, `ACTIVE`, `RECOVERY`, `PASSWORD_EXPIRED` and `LOCKED_OUT` count
as enabled. Any other status fails the read with `malformed_response`.

Not verified: the API service app is assumed to need an admin role and DPoP is
assumed to have to be disabled; the `DEPROVISIONED` status filter is assumed to
work. None of this has been run against a real Okta organisation.

## Connect Microsoft Entra

The Microsoft Entra connection uses client credentials against Microsoft Graph.

1. Register an application in the Entra tenant and create a client secret.
2. Grant the application permissions `User.Read.All` and `GroupMember.Read.All`
   and grant admin consent.
3. Save the connection with the tenant id (a UUID), the client id and the
   client secret. Optionally set `match_attribute` to `mail_nickname` to match
   SCIM-managed accounts on the directory `mailNickname` instead of the
   directory user id (the default is `id`).

What the check sends: `POST https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token`
with the client credentials and the
`https://graph.microsoft.com/.default` scope; then it reads every page of
`GET https://graph.microsoft.com/v1.0/users` and
`GET https://graph.microsoft.com/v1.0/groups/{group_id}/members`, both with
`$select=id,displayName,userPrincipalName,mail,mailNickname,accountEnabled` and
`$top=999`, following `@odata.nextLink`.

Members whose `@odata.type` is not `#microsoft.graph.user` are ignored. A
member returned with only `id` and `@odata.type` (the app cannot read its
properties) fails the whole read with `insufficient_permission`. Emails are the
user's `mail` and `userPrincipalName`; a user is disabled when `accountEnabled`
is false.

Not verified: the application permissions, page size, `$select` and member
object shape have not been checked against a real tenant.

## Credential handling

- The credential is write-only through the API: no response returns it.
- It is stored encrypted with Fernet using `FERNET_KEY` in
  `directory_connections.credential_ciphertext`. It is deliberately not stored
  in the `secrets` table, which pipelines can reach.
- It is left out of the organisation data export (`org_deletion.py`); the
  export includes the group links and the check runs.
- Fernet key rotation re-encrypts it with the other encrypted stores.
- Saving a connection, deleting a connection, saving group links and starting a
  check are audited.
- Changing the provider, the address (Okta host name or Entra tenant id) or the
  client id requires entering the credential again (422 without it). Changing
  the provider also deletes every group link, because group ids belong to one
  directory.
- An Okta credential must be an unencrypted RSA private key in PEM format; the
  client id must be 1 to 255 letters, digits, underscores or hyphens; a
  credential is capped at 16384 characters.

## Link teams to directory groups

`PUT /group-links` replaces the whole set of links:

```json
{
  "items": [
    {"team_id": "<team-uuid>", "group_id": "<directory-group-id>"}
  ]
}
```

- A link is an explicit statement that a team mirrors a directory group. Teams
  are never matched by name.
- At most 200 links are accepted. Duplicate pairs are collapsed. Each item must
  name an existing (not deleted) team in the organisation.
- A group id must match `^[A-Za-z0-9-]{1,100}$`.
- A team may be linked to more than one group. The comparison treats the union
  of the linked groups as the team's expected membership.
- Deleting the connection deletes every link.

## Run a check and read the result

`POST /runs` queues a check once a connection and at least one link exist. It
returns 202 with the new run (`status: "running"`). A second `POST /runs` while
one is running returns 409, and one organisation has at most one running run (a
partial unique index, `uq_directory_check_runs_one_running`). `GET /runs/latest`
returns the latest run.

A run carries `id`, `status` (`running`, `succeeded` or `failed`), `error_code`,
`started_at`, `finished_at`, `counts`, `findings` and `truncated`.

- A succeeded run lists its findings and its counts: the seven finding-type
  counts plus `total`, `accounts_checked`, `teams_checked` and
  `directory_users`. At most 500 findings are kept; when there are more,
  `truncated` is true and `counts.total` is the full count.
- A failed run carries a fixed `error_code`, no findings and no counts. A
  failed read can never look like an empty (in sync) result.

### Finding types

| Type | Meaning |
|---|---|
| `scim_missing_from_group` | A member of a linked team whose account is SCIM-managed (has an external id) is matched to a directory user who is not in any of the team's linked groups. |
| `local_missing_from_group` | A member of a linked team whose account is not SCIM-managed is matched by email to a directory user who is not in any of the team's linked groups. |
| `group_member_not_in_team` | A member of a linked directory group is matched to a Farna Control account that is not a member of the linked team. |
| `group_member_without_account` | A member of a linked directory group has no matching active Farna Control account. |
| `disabled_in_directory` | A matched account's directory user is disabled. |
| `not_found_in_directory` | A SCIM-managed account is not found in the directory read. |
| `unmatched_user` | A member of a linked team could not be matched to a directory user (for example an email shared by more than one directory user, or an email that matched nobody), or an account matched ambiguously. |

Each finding names the people involved: `type`, `team_id`, `team_name`,
`account_id`, `email`, `display_name` and `directory_user_id` (absent when not
known; a `group_member_without_account` finding has no `account_id`).

### Error codes

A failed run carries one of these fixed codes, never a provider response body:

| Code | Meaning |
|---|---|
| `not_configured` | No directory connection is saved. |
| `no_group_links` | No team is linked to a directory group. |
| `credential_unreadable` | The stored credential could not be decrypted or used. |
| `auth_failed` | The directory refused the credential. |
| `forbidden` | The directory refused access. Check the application permissions. |
| `not_found` | The directory could not find the group or endpoint. |
| `provider_error` | The directory answered with another HTTP error status. |
| `insufficient_permission` | The application is missing a required permission (for example an Entra member the app cannot read). |
| `invalid_configuration` | The saved connection settings are not valid for the provider. |
| `malformed_response` | The directory returned a response the read could not parse. |
| `redirect` | The directory answered with a redirect, which is not followed. |
| `unsafe_next_link` | A pagination link pointed at another host or scheme; the read stopped. |
| `page_limit` | The read hit the 1000-page cap and stopped. |
| `rate_limited` | The directory rate-limited the request after the retries. |
| `timeout` | The directory did not answer within the deadline (a read past 540 seconds is recorded as `timeout`). |
| `network_error` | The directory could not be reached. |
| `blocked_address` | The configured directory address was refused by the outbound address guard. |
| `enqueue_failed` | The check could not be queued (503). |
| `stale` | The run was still running after 15 minutes and was marked failed. |
| `internal_error` | The check failed unexpectedly; the message text is never stored. |

The panel shows a readable message for these codes and a generic message when
it meets an unknown code.

## Matching rules and intentional choices

- **Teams are linked, never name-matched.** Only the admin's links decide which
  directory groups a team is compared with.
- **Accounts considered:** active human organisation members whose membership is
  not deactivated and whose account is not a break-glass account. Break-glass
  accounts are local by design and excluded from the comparison.
- **SCIM-managed accounts** (the org membership carries an external id) are
  matched by that external id against the directory user id, or, for Entra with
  `match_attribute: mail_nickname`, against the directory `mailNickname`
  (case-insensitive). SCIM accounts claim their directory user first, so an
  email match cannot take it.
- **Other active human members** are matched by email address
  (case-insensitive) against the directory user's email fields (Okta
  `profile.email` and `profile.login`; Entra `mail` and `userPrincipalName`).
- **Shared or ambiguous emails** are not resolved arbitrarily: a directory
  email shared by more than one user, or a candidate already claimed by another
  account, is reported as `unmatched_user`.
- **Disabled in the directory** is reported for a matched account; it is not a
  reason to drop the account from the comparison.
- A non-SCIM account outside every linked team is not reported when it matches
  nothing in the directory.

## Retention and limits

- Runs (including their findings) are purged 90 days after they started
  (`RUN_RETENTION`), by the hourly `directory_check_cleanup` cron and when
  `GET /runs/latest` or `POST /runs` runs.
- A run still `running` after 15 minutes (`STALE_AFTER`) is marked failed with
  `stale`.
- One running run per organisation.
- At most 500 findings per run are kept; more sets `truncated`.
- At most 200 team-to-group links per organisation.
- A directory read has a 540-second deadline inside a 600-second job timeout, a
  20-second per-request timeout (5-second connect), and stops after 1000 pages.
- Pagination links are followed only on HTTPS and exactly the expected host.
  Requests use the SSRF-pinned HTTP client and redirects are not followed.
- Rate limiting: HTTP 429 is retried up to four times using `Retry-After`, the
  `X-Rate-Limit-Reset` header, or exponential backoff; a wait longer than 60
  seconds fails with `rate_limited`.

## Known limitations and unverified behaviour

- **Report-only slice 1.** Scheduled checks, alerts and opt-in automatic removal
  are later slices and are not built.
- **Not verified against real Okta or Microsoft Entra tenants.** Everything
  above was built and tested against faked provider responses, not a live
  tenant. For Okta, the need for DPoP to be disabled, the admin role on the API
  service app and the `DEPROVISIONED` status filter are assumptions that have
  not been confirmed; for Entra, the application permissions and the Graph
  response shape are unconfirmed.
- **App-unassigned users are not detected.** The check has no view of
  identity-provider application assignments; it compares accounts with the
  directory users and group members the registered application can read.
- **An Entra member the app cannot read fails the run.** A member returned with
  only `id` and `@odata.type` fails the read with `insufficient_permission`; it
  is never silently skipped, so grant `GroupMember.Read.All` and
  `User.Read.All` with admin consent.
- **An unrecognised Okta user status fails the read.** Only the statuses listed
  above are accepted.
- **A non-SCIM member is matched by email only.** A local account whose Farna
  Control email differs from its directory email is reported unmatched or
  missing; it is not matched by name.
- **A check does not find what the read cannot see.** Group members the
  provider does not return are outside the comparison.

## IdP resync

This guide does not document an identity-provider resync path yet. A later
slice will document one only after verifying what Okta "Push Now" and Microsoft
Entra restart actually send. That verification has not been done.
