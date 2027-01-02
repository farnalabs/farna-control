# SCIM 2.0 security questionnaire answer bank (DRAFT)

> **Status: DRAFT. Not validated against a live identity provider.** These
> answers describe the SCIM 2.0 surface built on this branch and point to the
> code, matrix and acceptance contract that support each statement. Only
> partial Okta and Microsoft Entra recordings exist and no criterion has passed
> (FAR-3239), so do not present SCIM as validated or available and do not
> claim completed IdP validation. SCIM is disabled by default and planned for
> Beta.

Every answer below has an evidence pointer. The acceptance contract records the
observations that are still **blocked** until FAR-3239; a blocked criterion is
not passed.

## 1. Authentication

**Q: How is the SCIM endpoint authenticated?**

A: With a bearer credential sent as `Authorization: Bearer <token>`: either the
shared static token, `FARNA_CONTROL_SCIM_TOKEN`, or a one-hour access token
from an OAuth 2.0 client credentials client
(`docs/scim/oauth-client-credentials.md`; not yet verified against Okta or
Entra). Client secrets are shown once and stored hashed, and rotating or
revoking a client invalidates its tokens on their next request. Only an active
system administrator who is an admin of the SCIM organisation can create or
rotate a client, and it stops working if the person who minted its secret is
deactivated, removed from the organisation or loses either role, until another
such administrator rotates it. Whoever can set the server's environment or the
runtime-config override controls the static token. There is no user JWT and no
per-tenant identity. The static token is hot-reloadable and durable: it is
seeded from the process environment and an admin runtime-config override
(validated against the same strength bar, encrypted at rest and persisted in the
deployment-wide `system_config` store) rotates it without a restart across every
process within a bounded in-process refresh window (at most 5 seconds,
single-flight, one store read per window per process, only for a bearer-bearing
SCIM API request), with the old token refused and the rotation surviving a
restart; clearing the override deletes the persisted value and reverts to the
boot-time environment token. The persisted override is re-encrypted by Fernet
key rotation and decrypts with `FERNET_KEY_OLD` during the rotation window. A
configured token must be at least 32 characters and pass an entropy check (it
cannot be a repeated character, a short repeated block or a long sequential
run); an enabled surface with a weak token fails at startup. The comparison runs
in constant time on UTF-8 bytes, so a non-ASCII credential returns a clean
`401`. The surface is disabled by default and its router is not mounted until
`FARNA_CONTROL_SCIM_ENABLED=true`.

Evidence: `backend/src/farna/auth/scim_auth.py`;
`backend/src/farna/settings.py` (`validate_scim_boot_config`,
`scim_token_weakness`); `backend/src/farna/api/main.py` (router mounted only
when enabled); `docs/configuration-reference.md` (SCIM section);
`docs/scim/conformance-matrix.yaml` (`rfc7644-authentication`);
`backend/tests/unit/auth/test_scim_auth.py`.

## 2. Shared-secret blast radius

**Q: What is the blast radius if the SCIM token leaks?**

A: The token authenticates into one explicitly configured organisation,
`FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`, and nothing else. There is no first-org
fallback: an enabled instance without that setting fails closed. A holder can
provision, update, deactivate and delete SCIM users and groups in that
organisation, subject to the break-glass and last-admin protections. They cannot
choose another tenancy through SCIM, because the target organisation is not
taken from the request. The token cannot be used to read or modify a break-glass
account, cannot change a user's role and cannot write the account-global
`accounts.active` ban (see sections 4 to 7).

There is one shared static token per install and no per-tenant token. An OAuth
client secret reaches the same one organisation and can be revoked without a
restart. Enabling SCIM on
a shared or multi-tenant install is unsupported and unsafe. Mitigations for the
single-organisation scope are: the explicit target organisation with no
fallback, a boot-seeded hot-reloadable durable token, the dedicated rate limit
and failed-auth lockout, and fail-closed success-path auditing.

Evidence: `docs/scim/shared-deployment-prerequisites.md`;
`backend/src/farna/auth/scim_auth.py`; `backend/src/farna/settings.py`;
`docs/scim/conformance-matrix.yaml` (`rfc7644-per-tenant-tokens`).

## 3. Tenancy and row-level security

**Q: How is tenant isolation enforced for SCIM?**

A: Every SCIM data route runs its database work inside a transaction with
`set_rls_org(session, principal.organisation_id)` before reading or mutating.
All list, count, filter and mutation queries are scoped to that configured
organisation. Group member references are validated against live memberships
in the same organisation, so a group update cannot attach a cross-tenant user.
The surface serves exactly one organisation; a shared or multi-tenant deployment
is not supported.

Evidence: `backend/src/farna/api/routes/scim.py` (`set_rls_org` in every data
route; `_resolve_group_member_ids`);
`backend/src/farna/db/crud/scim.py`; `docs/scim/acceptance-contract.md` (AC13
requires a real PostgreSQL install with RLS, currently blocked);
`backend/tests/integration/scim/test_scim_postgres_conformance.py`.

## 4. Break-glass exclusion

**Q: Can SCIM read, deactivate or delete a break-glass account?**

A: No. Break-glass accounts are excluded from SCIM lists, and a SCIM `GET` of a
break-glass id returns `404` with `scimType: noTarget`. A SCIM mutation against
one is refused with a generic error that never discloses the protected status,
and a create colliding with an existing break-glass account returns the same
generic `409` as an ordinary existing account with no mutation. A group member
reference to a break-glass account is rejected as `400 invalidValue` without
adding any member. Live database verification of the before/after state is AC8
in the acceptance contract and is blocked pending the FAR-3239 run.

Evidence: `backend/src/farna/api/routes/scim.py` (`_is_break_glass`,
`_require_human_scim_user`, `_resolve_group_member_ids`);
`backend/src/farna/db/crud/scim.py`; `backend/tests/unit/scim/test_scim_break_glass.py`;
`docs/scim/acceptance-contract.md` (AC8); `docs/scim/baseline.md` (AC8 blocked).

## 5. No global `accounts.active` mutation

**Q: Does a SCIM deactivation disable the account globally?**

A: No. SCIM deactivation, deletion and reactivation are membership-scoped: they
set or clear `org_memberships.deactivated_at` (and set/clear
`org_memberships.scim_deleted_at` for a SCIM delete or re-create) for the
configured organisation
through the caller-bound `deactivate_break_glass` SECURITY DEFINER or the
membership revive path. They never write the account-global `accounts.active`
flag, which is the operator-only global ban. A SCIM reactivation never lifts an
operator ban. Live database verification is AC9 and is blocked pending the
FAR-3239 run.

Evidence: `backend/src/farna/db/crud/scim.py` (module docstring,
`scim_deactivate_user`, `scim_delete_user_by_id`, `scim_revive_user`,
`scim_update_user`); `backend/src/farna/api/routes/scim.py`;
`backend/tests/integration/scim/test_scim_lifecycle_postgres.py`
(`test_revive_never_lifts_an_operator_ban`);
`docs/scim/acceptance-contract.md` (AC9); `docs/scim/baseline.md` (AC9
blocked).

## 6. Machine audit provenance and atomicity

**Q: How are SCIM changes attributed and are they atomic?**

A: Every successful user and group mutation that changes state writes exactly
one audit event inside the same database transaction as the mutation. A no-op
idempotent repeat (a re-POST returning the existing visible resource, or a repeat
DELETE) writes no success event. The event types are
`scim_user_created`, `scim_user_updated`, `scim_user_deleted`,
`scim_group_created`, `scim_group_updated` and `scim_group_deleted`. SCIM has
no authenticated human identity, so the actor is a machine principal:
`actor_user_id` is null, the payload carries `principal_kind` `machine` and
`channel` `scim`, and the event is never attributed to a fabricated human admin.
The deactivation authority resolution (first active non-break-glass admin) is
used only because the SECURITY DEFINER needs a real caller account, never as the
audit actor. A refused or failed mutation leaves the resource unchanged and
records a failure-path event carrying the target resource id and reason where
bound; the failure-path event cannot replace the error response.

Evidence: `backend/src/farna/api/routes/scim.py` (`get_scim_audit_principal`,
`append_machine_audit_event`, `bind_audit_resource`, `bind_audit_reason`);
`backend/src/farna/core/audit_coverage.py`;
`backend/tests/unit/scim/test_scim_mutation_audit.py`;
`backend/tests/unit/scim/test_scim_break_glass.py`;
`docs/scim/acceptance-contract.md` (AC10, blocked).

## 7. Fail-closed audit

**Q: Is SCIM auditing fail-closed?**

A: On the success path, yes. The success event is written inside the mutation
transaction through `append_machine_audit_event`. If that append fails, the
transaction rolls back, the provisioning change is not committed, and the
request returns an error (for example `503` on create). A provisioning change
cannot land without its audit evidence. The failure-path attempt event for a
refused or failed request is written after rollback and is best-effort: an
audit failure there is logged and never replaces the error already being
returned.

Evidence: `backend/src/farna/core/audit_coverage.py`
(`append_machine_audit_event`, `audited(..., success_event_inline=True)`);
`backend/src/farna/api/routes/scim.py`;
`backend/tests/unit/scim/test_scim_mutation_audit.py`
(`test_forced_append_failure_aborts_the_transaction`); `docs/scim/baseline.md`
(AC10 blocked).

## 8. Token handling

**Q: How is the SCIM token handled and protected?**

A: The token is seeded from the process environment and never logged, and is
compared in constant time. A runtime-config rotation is validated against the
same strength bar without echoing it, encrypted with the instance Fernet key and
persisted in the deployment-wide `system_config` store; every API process
refreshes it through a bounded in-process cache (at most one store read per
5-second window, single-flight, only for a bearer-bearing SCIM API request), so
the rotation is adopted within at most 5 seconds across processes and survives a
restart. Missing-bearer 401s, locked-out or throttled traffic and the bare
`/scim` / `/scim/` paths never open a store transaction per request; if the
store cannot be read the request fails closed with `503` only after the SCIM
failed-auth lockout and request ceiling have been enforced. A Fernet key
rotation re-encrypts the persisted override and reads fall back to
`FERNET_KEY_OLD` during the rotation window. Clearing the override deletes the
persisted value and reverts to the boot-time environment token. The rate limiter
keys a static bearer token's bucket by a SHA-256 digest of the presented
credential, never the raw value (an OAuth access token is keyed by client id and
secret generation instead), and stores no raw token in a cache key or log line.
Audit events carry the HTTP method, path, outcome, request id and provenance
markers, not the token or a raw request
body. The conformance harness redacts `Authorization`, `Cookie` and related
headers to `[REDACTED]` and refuses to write a fixture containing the live
token.

Evidence: `backend/src/farna/auth/scim_auth.py`;
`backend/src/farna/api/middleware/rate_limiter.py` (`_scim_token_key`);
`backend/src/farna/settings.py`; `docs/configuration-reference.md` (SCIM token
rotation); `docs/scim/acceptance-contract.md` (AC11 and AC14);
`scripts/scim_conformance/README.md`.

## 9. Rate limits and lockout

**Q: What protects the SCIM endpoint from brute force and flooding?**

A: The SCIM surface has its own limiter, separate from the API and auth
limiters:

- Request ceiling: 60 requests per 60 seconds by default. A static bearer token
  is keyed by a digest of the credential; an OAuth access token is keyed by its
  client id and secret generation, so another token for the same secret shares
  the bucket, a rotation starts a new generation's bucket, and older generations
  share one `:stale` bucket. A request with no bearer credential is keyed by
  source IP. Exceeding the ceiling returns `429` with `Retry-After` and the SCIM
  error envelope (`scimType: tooMany`).
- Failed-auth lockout: 10 failed authentications per 60 seconds per identity
  (presented token and source IP tracked separately), with escalating backoff
  from 60 seconds, doubling per strike and capped at one hour. The strike count
  survives the failure window; a successful authenticated request clears that
  identity's ladder.
- Global ceiling: 100 failed authentications per minute across all identities,
  so rotating tokens and source IPs cannot evade the per-identity counters.
- A request presenting the configured token bypasses the failed-auth lockout
  (including the global ceiling) but still consumes the request ceiling.

The request ceiling needs Redis: without Redis it is disabled with a logged
warning, and a Redis error at request time fails open with a warning. The
failed-auth lockout is process-local (one counter per process on a multi-process
deployment). The shipped front doors also apply their own SCIM rate limit and a
2 MB body cap (nginx: 50 r/s, burst 100; Caddy: 3000 events per minute).

Evidence: `backend/src/farna/api/middleware/rate_limiter.py`
(`ScimRateLimitMiddleware`, `_ScimFailureTracker`);
`backend/tests/unit/api/test_rate_limiter_scim.py`;
`docs/configuration-reference.md` (SCIM rate limiting and lockout);
`deploy/nginx/default.conf`; `deploy/caddy/Caddyfile`;
`docs/scim/conformance-matrix.yaml` (`rfc7644-authentication`,
`deployment-frontdoor-routing`).

## 10. No privilege escalation

**Q: Can SCIM escalate privileges?**

A: No role escalation path is wired. A SCIM-created user receives the `runner`
organisation grant; a SCIM PUT or PATCH does not update the organisation role
(the functional role update is intentionally unwired under ADR 047). A new SCIM
group membership is created with the team role `viewer`; the role is never
taken from the identity provider payload. Group member references are validated
to be live human accounts in the target organisation and never service
principals or break-glass accounts. A deactivation or delete that would leave
the organisation with no active admin is refused `409` (and `503` if the guard
cannot be evaluated). Break-glass accounts cannot be addressed (section 4).

Evidence: `backend/src/farna/db/crud/scim.py` (`scim_create_user` default
`org_role="runner"`; `scim_add_group_member` default `role="viewer"`);
`backend/src/farna/api/routes/scim.py` (module docstring on the unwired role
update; `_resolve_group_member_ids`; `_deactivate_scim_user`, `delete_user`);
`backend/tests/integration/scim/test_scim_postgres_conformance.py`.

## 11. Single-organisation scope

**Q: Is SCIM multi-tenant?**

A: No. SCIM is self-hosted and single-organisation only. It serves one
explicitly configured organisation, whichever credential is used. Multi-tenant
or shared SCIM is not supported and is not built. Per-tenant tokens, removal of
every global account mutation, per-token rate limits and quotas, tenant-scoped
audit provenance and a dual-token rotation window are documented prerequisites
for any shared deployment, and none of them exists today.

Evidence: `docs/scim/shared-deployment-prerequisites.md`;
`backend/src/farna/auth/scim_auth.py`; `docs/scim/acceptance-contract.md`
(AC13, real install); `docs/scim/conformance-matrix.yaml`
(`rfc7644-per-tenant-tokens`).

## 12. Non-goals and supported-subset boundary

**Q: What does SCIM deliberately not support?**

A: Bulk operations (`/Bulk`), sorting, ETags/conditional requests, `/Me`,
`POST /.search`, password change and per-tenant tokens are deliberately not
supported and are advertised as unsupported in `ServiceProviderConfig`. The
surface is a supported subset of RFC 7643 and RFC 7644, not full protocol
coverage, and the conformance matrix records no known gaps. The four
supported-subset gaps previously recorded are closed: `emails.value` filters
every stored SCIM email value (falling back to the account `userName` email only
when no email list is stored and matching nothing when emails is explicitly
unassigned); `manager.$ref` is echoed as the URI of the manager User resource
whenever a manager value is stored and is accepted on write, with
`manager.displayName` resolved only for an organisation member with a display
name of its own (not merely the userName fallback);
mixed-case write attribute keys are persisted and rendered in canonical
attribute-name case while values keep their case; and the native single-port
SPA fallback excludes the `/scim` path space so an unmatched `/scim` path is a
404 JSON/SCIM error rather than `index.html` whether SCIM is enabled or
disabled.

Evidence: `docs/scim/conformance-matrix.yaml` (`non_goals`, `known_gaps`);
`docs/scim/conformance-matrix.md`; `backend/src/farna/api/routes/scim.py`
(`get_service_provider_config`); `backend/src/farna/api/scim/filter.py`;
`backend/src/farna/api/scim/validation.py`; `backend/src/farna/api/scim/patch.py`;
`backend/src/farna/api/main.py`.

## 13. Validation status

**Q: Has SCIM been validated against Okta and Microsoft Entra?**

A: Not yet. Parts of the user lifecycle have been recorded from live Okta and
Microsoft Entra tenants, and Okta group create. Okta group membership updates
failed in that run and the fix has not been re-run live; Entra groups are
untested. No criterion in the baseline is passed; all are **blocked**. Do not claim completed IdP validation, and do not advertise
SCIM as available: it is disabled by default and planned for Beta.

Evidence: `docs/scim/baseline.md`;
`docs/scim/acceptance-contract.md` (AC1, AC2, AC14);
`docs/scim/conformance-matrix.md`.

## 14. Hand edits of SCIM-managed records

**Q: Can an org admin change a SCIM-managed user or team by hand?**

A: Not while SCIM is operating for the organisation. An org admin is refused
`409` (a `scim_managed:` detail) on deactivating or reactivating a SCIM-managed
user (including a changed `is_active` on the user update route and re-inviting a
deactivated SCIM-managed user), on resetting that user's password when the
account is SCIM-managed in any SCIM-enforced organisation (even if the caller's
own membership is unmarked), on adopting a SCIM-managed account into another
organisation through user creation, on removing or restoring the membership
through the system-admin organisation member routes, and on renaming, deleting
or adding or removing a member of a SCIM-managed team. Deactivation checks every
organisation where the caller is a live admin, because the deactivation definer
applies to all of them. A non-exempt account that is a member of a SCIM-managed
team cannot be deactivated or removed from the organisation by hand (`PUT
/api/v1/admin/users/{user_id}` with `is_active=false`, `POST
/api/v1/admin/users/{user_id}/deactivate`, or `DELETE
/api/v1/admin/orgs/{org_id}/members/{account_id}`; `409` team-membership
detail). System-admin and break-glass accounts are exempt from those
team-membership guards. `POST /api/v1/admin/users/{user_id}/deactivate` and
`DELETE /api/v1/admin/orgs/{org_id}/members/{account_id}` preserve their
SCIM-managed team memberships and remove their other team memberships; a
permitted `PUT /api/v1/admin/users/{user_id}` with `is_active=false` only
tombstones the org membership and leaves all team memberships unchanged. Service
account decommission still runs but preserves those team memberships. SSO
sign-in and invitation acceptance cannot reactivate a
deactivated SCIM-managed membership, invitation acceptance cannot set a local
password on a SCIM-managed account, and SSO group mappings do not add members to
a SCIM-managed team. Team rename, delete and member add/remove mutations (hand
edits and SCIM writes) take the team row lock before checking the lock or
writing, and SSO group mappings take the team row lock before adding a member.
Existing-membership writes on the hand admin user and system-admin member
routes, existing-membership invitation acceptance and SSO provisioning, and SCIM
user membership writes take the membership row lock before checking SCIM state
or writing, and `account_is_scim_managed_anywhere` locks every membership row
for the account.
Locks are acquired in one order: membership rows by ascending organisation id,
then team rows by ascending team id, then the last-admin advisory lock. SCIM
user deactivation and deletion, and admin user deactivation, lock every target
membership row in ascending organisation-id order inside the bootstrap read
before the last-admin guard and definer, and SSO group mappings process their
matched mappings in ascending team-id order. Removal locks the target's
current-organisation team rows before the last-admin advisory lock and takes no
new team row lock after it; it removes only memberships whose team was in that
pre-advisory locked set, re-checking `scim_managed` under the existing row lock,
and leaves a concurrently added membership in another team untouched. It rolls
back with `409` if a pre-locked team is SCIM-managed (an exempt account instead
keeps that SCIM-managed team membership and removes the other pre-locked team
memberships). The user's organisation role, a team's description and its
members' team roles stay editable. SCIM operates while it is enabled for the
configured target organisation with a plan including `scim`, and either
`FARNA_CONTROL_SCIM_TOKEN` is configured or a live non-revoked OAuth client
exists whose minter is currently authorised (an active system administrator with
live admin membership of the organisation, never break-glass). The lock lifts
when disabled, when neither credential is live (token removed with no live OAuth
client), when another organisation is the target, or when the plan lacks `scim`,
and there is no override; system-admin and break-glass accounts are never
locked, including by the team-membership guards, and their SCIM-managed team
memberships are preserved when they are deactivated or removed. The admin user
list, team reads and the system-admin org member list report `scim_managed` only
while the lock applies (the admin user list also reports `scim_managed_anywhere`
for an account managed in the enforced target organisation), and the admin UI
badges those records and disables the matching controls.

Evidence: `backend/src/farna/core/scim_managed.py`;
`backend/tests/unit/scim/test_scim_managed_lock.py`;
`docs/scim/provisioning.md` (SCIM-managed records and the hand-edit lock);
`docs/configuration-reference.md` (SCIM-managed records and the hand-edit lock).
