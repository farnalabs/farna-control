from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.jwt import AuthenticatedPrincipal


def credential_scope_for_principal(principal: AuthenticatedPrincipal) -> str | None:
    from farna.auth.api_key import KEY_SCOPE_ORG
    from farna.db.rls import CREDENTIAL_SCOPE_ORG

    if getattr(principal, "run_scoped_key", False):
        return None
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
    scope = credential_scope_for_principal(principal)
    if scope is None:
        return
    from farna.db.rls import set_rls_credential_scope

    await set_rls_credential_scope(session, scope)
