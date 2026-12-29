"""Principal-derived RLS credential-scope binding (ADR 070 §5).

Kept in its own module so core read paths can bind the credential scope without
importing the FastAPI auth dependency module (which imports the API layer).
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.jwt import AuthenticatedPrincipal


def credential_scope_for_principal(principal: AuthenticatedPrincipal) -> str | None:
    """Return the RLS credential-scope value for a resolved principal, or ``None``.

    ADR 070 §5: the org-scoped-credential arm belongs ONLY to an org-scoped API
    key whose ``team_id`` is null. That credential has no team memberships, so
    a membership-bound runs-family policy would hide the organisation's runs
    from CI and dispatch; the named arm gives it team-blind visibility WITHIN
    its own organisation (never the admin arm, never the execution-context
    escape).

    Every other credential gets ``None`` (the GUC stays unset): browser JWTs
    (including org admins, who already have their own arm), user-scoped keys
    (they act as their human owner's identity), team-scoped keys (they keep
    their team boundary), and a legacy key without a scope stamp fails CLOSED.

    The decision reads ONLY server-side principal fields resolved by the auth
    path: ``via_api_key``, ``organisation_id``, ``key_scope`` and ``team_id``.
    It takes no request, body, header or query input — the request body carries
    a team field, so deriving the scope from request data would let a client
    select its own RLS arm.
    """
    from farna.auth.api_key import KEY_SCOPE_ORG
    from farna.db.rls import CREDENTIAL_SCOPE_ORG

    if not getattr(principal, "via_api_key", False):
        return None
    if getattr(principal, "organisation_id", None) is None:
        return None
    if getattr(principal, "key_scope", None) != KEY_SCOPE_ORG:
        return None
    if getattr(principal, "team_id", None) is not None:
        return None
    return CREDENTIAL_SCOPE_ORG


async def apply_principal_credential_scope(session: AsyncSession, principal: AuthenticatedPrincipal) -> None:
    """Set ``app.credential_scope`` on *session* from the resolved *principal*.

    The ONLY route-facing entry point for the GUC: it derives the value from
    the server-side principal binding (:func:`credential_scope_for_principal`)
    and issues ``db.rls.set_rls_credential_scope`` only when a value applies. A
    principal with no credential scope issues no statement at all, so calling
    this on a request-path transaction is a no-op for JWTs and for team-scoped
    or user-scoped keys. Callers must already be inside an active transaction
    with the organisation context bound.
    """
    scope = credential_scope_for_principal(principal)
    if scope is None:
        return
    from farna.db.rls import set_rls_credential_scope

    await set_rls_credential_scope(session, scope)
