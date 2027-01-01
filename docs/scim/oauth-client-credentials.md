# SCIM authentication with OAuth 2.0 client credentials

> **Not yet verified against real Okta or Microsoft Entra ID.** Everything below
> comes from the code, its tests and the vendors' public documentation. No Okta
> or Entra tenant has driven this flow. SCIM itself is disabled by default and
> planned for Beta; see [provisioning.md](provisioning.md).

`/scim/v2` accepts either of two bearer credentials. The static
`FARNA_CONTROL_SCIM_TOKEN` works as before. An OAuth 2.0 client credentials
client (RFC 6749 section 4.4) is the alternative: the identity provider
exchanges a client id and secret for a short-lived access token. With OAuth you
do not need to set `FARNA_CONTROL_SCIM_TOKEN` at all.

## Prerequisites

- `FARNA_CONTROL_SCIM_ENABLED=true`.
- `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` set to your organisation. SCIM stays
  single-organisation: clients are managed in that organisation, and only its
  clients are issued tokens.
- A system administrator to create and rotate clients (see below).
- `FARNA_CONTROL_PUBLIC_URL` set, so the URLs shown in the app are correct.
- A plan that grants the `scim` feature.

## Who can mint credentials

SCIM writes user accounts, which are shared across the whole install, so only an
active **system administrator** who is also an admin of the SCIM organisation can
create or rotate a client. Break-glass accounts cannot. Organisation admins can
list and revoke clients.

A client keeps working only while the person who minted its current secret still
meets that bar. This is checked when a token is issued and on every `/scim/v2`
request. **Losing that standing stops the client**: removing their system
administrator grant, demoting them from organisation admin, or removing,
deactivating or deleting them in Farna Control. The identity provider cannot do
this: SCIM answers `403` for any system administrator, and every minter is one.
So when you offboard a minter, remove their system administrator grant or
deactivate them in the app. Provisioning then fails with `401` until another
system administrator who is an admin of the organisation rotates the secret,
which makes the client theirs; update the identity provider with the new secret.
Rotate before you offboard the minter to avoid an outage. The client list shows
who minted each secret and whether they still qualify.

This stop is not permanent. **If the minter is reactivated, or regains both
roles, the old secret works again**, and so does any access token from it that
has not expired. After a suspected compromise, do not rely on deactivation:
revoke the client, or have another qualifying system administrator rotate its
secret, and do so before the minter is reactivated.

The static `FARNA_CONTROL_SCIM_TOKEN` is controlled by whoever can set the
server's environment and is not affected.

The same live-client rule controls the SCIM-managed hand-edit locks and the
`scim_managed` flags. In an OAuth-only install (no static token), SCIM is
operating while the target organisation has at least one non-revoked client
whose minter is currently authorised as above. Revoking the last live client,
or removing its minter's system-admin or admin-membership authority, lifts the
locks and clears the flags while keeping the stored `scim_managed` markers;
the locks return when a live authorised client exists again.

## Create a client

As a system administrator, open the SSO settings page and use **SCIM provisioning
clients**. Name the client, create it and copy the client secret: it is shown
once and only a hash is stored. The card also shows the two URLs you need:

| Value | URL |
|---|---|
| SCIM base URL (Tenant URL) | `https://<your-install>/scim/v2` |
| Token endpoint | `https://<your-install>/scim/oauth/token` |

The same actions are available at `/api/v1/admin/scim/clients`
(`GET` to list, `POST` with `{"name": "..."}` to create,
`POST .../{id}/rotate`, `DELETE .../{id}`). Create and rotate require a
signed-in system administrator and revoke a signed-in organisation admin. The
list also accepts an admin `mk_` API key.

## Microsoft Entra ID

Microsoft's
[SCIM tutorial](https://learn.microsoft.com/en-us/entra/identity/app-provisioning/use-scim-to-provision-users-and-groups)
(read 2026-12-28) describes these fields on a non-gallery app's provisioning
configuration:

1. **Authentication method**: OAuth2 Client Credentials Grant.
2. **Tenant URL**: the SCIM base URL.
3. **OAuth token endpoint**: the token endpoint.
4. **Client ID** and **Client Secret**.
5. **How credentials are sent**: Header (HTTP Basic), Body or Both. All three
   are accepted. With Both, the two copies must be identical or the request is
   refused.
6. **OAuth 2.0 scopes**: leave empty. Any value is ignored.

Then run **Test Connection**.

## Okta

Okta's
[SCIM provisioning help page](https://help.okta.com/en-us/content/topics/apps/apps_app_integration_wizard_scim.htm)
(read 2026-12-28) says to select OAuth 2.0 authentication, choose the **Client
Credentials** grant, then provide the access token and authorization endpoints,
client ID and client secret. It also says SCIM provisioning can be added to
custom SAML or SWA integrations, and to OIDC integrations created with the
Okta Integration Wizard.

- **SCIM connector base URL**: the SCIM base URL.
- **Access token endpoint URI**: the token endpoint.
- **Client ID** and **Client Secret**: from the client you created.
- **Authorization endpoint**: Farna Control has none, because this grant does
  not use one. If Okta insists on a value, we do not yet know what it does with
  it.

Okta's page does not say how it sends the credentials; both HTTP Basic and the
request body are accepted.

## The token request

```bash
curl -s -X POST "https://<your-install>/scim/oauth/token" \
  -u "$SCIM_CLIENT_ID:$SCIM_CLIENT_SECRET" \
  -d grant_type=client_credentials
```

The response is
`{"access_token": "...", "token_type": "Bearer", "expires_in": 3600, "scope": "scim"}`.

- Errors use the RFC 6749 shape: `invalid_client` (401), `invalid_request`,
  `unsupported_grant_type` and `unauthorized_client` (400, plan does not grant
  SCIM).
- Credentials in the URL are refused.
- The access token works only on `/scim/v2`.

## Rotation and revocation

Rotating a secret or revoking a client takes effect on the next request: old
secrets and already-issued tokens stop working at once. There is no overlap
window, so after a rotation update the identity provider straight away.
Revocation cannot be undone.

## Limits and audit

The token endpoint checks at most four client secrets at a time per process;
further requests wait up to ten seconds and then get `503`. It checks the client
secret before applying any rate limit, so bad
requests from elsewhere behind a shared proxy address cannot stop the identity
provider getting tokens. Refused requests share a per-source-address limit and
lockout; successful ones are counted per client. Requests with an access token
are counted per client and secret generation, so a token issued before a rotation
does not use up the new secret's budget.

Rejected User and Group writes made with an access token appear in the Users
page warnings like any other, including a body that is not valid JSON and a
server error while the client was being checked. A revoked or rotated token
raises no warning, except that a throttled request is accepted on the token's
signature and expiry alone. If the client cannot be checked at all, nothing is
recorded and the server log says so. Requests to the token endpoint are never
recorded.

Create, rotate, revoke, token issuance, refused token requests and requests
using a revoked, rotated or no longer authorised client are written to the
audit log. SCIM writes made with an access token record `scim_client_id`.
Refusals are recorded at most once per reason and client every five minutes per
process (all are logged). Secrets and tokens are never logged. Rotating `SECRET_KEY`
invalidates outstanding access tokens; client secrets keep working.
