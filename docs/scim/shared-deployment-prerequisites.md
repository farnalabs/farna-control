# SCIM shared-deployment prerequisites

SCIM 2.0 provisioning in Beta is **single-organisation and self-hosted only**. It
is not a shared or multi-tenant feature. This note records why, and what a shared
deployment would need first, so nobody enables SCIM on a shared install by
accident.

## The current model: one organisation

Today SCIM serves exactly one explicitly configured organisation:

- **One shared bearer token.** Authentication is a single shared secret
  (`FARNA_CONTROL_SCIM_TOKEN`). There is no per-tenant token and no per-connection
  identity.
- **One explicitly configured target organisation.** The organisation is named by
  `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`, never inferred.
- **No first-organisation fallback.** An enabled instance with no target
  organisation fails closed rather than defaulting to whichever organisation
  happens to exist first.
- **Off by default.** The surface is mounted only when
  `FARNA_CONTROL_SCIM_ENABLED=true`; otherwise the `/scim/v2/*` routes do not
  exist and the paths are absent from the API schema.
- Every mutation runs under organisation row-level security and is audited
  fail-closed.

## A shared or multi-tenant deployment is not supported

Serving more than one organisation from a single SCIM surface is **not built** and
is **not supported**. Before it could be offered, all of the following would have
to land. None of them exists today.

1. **Per-tenant tokens bound to an organisation**, stored hashed at rest, with
   create, rotate and revoke, and a last-used timestamp per token.
2. **Removal of every global account mutation from SCIM**, so one tenant's
   identity provider cannot change another tenant's principal state through any
   account-level operation.
3. **Per-token rate limits, quotas and IP allowlisting.**
4. **Tenant-scoped audit provenance** that carries no fabricated human actor and
   records a resource identifier on every event.
5. **A rotation story with a dual-token window and durable storage**, so a token
   can be rotated without an outage and survives a restart.

## What this note does not claim

- It does **not** claim per-tenant tokens are built.
- It does **not** claim multi-tenant or shared SCIM support.
- Enabling SCIM on a shared or multi-tenant install is unsupported and unsafe: the
  single shared token holder can provision into the configured organisation.

Owner: the authentication and SCIM surface. This note states prerequisites only;
it does not promise a timeline or a milestone beyond the single-organisation Beta
scope above.
