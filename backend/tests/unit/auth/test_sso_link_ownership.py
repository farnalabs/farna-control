"""An SSO sign-in takes over an EXISTING account only within the provider's reach (FAR-3688)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.routes import sso as sso_routes
from farna.auth.sso import SsoLinkDeniedError, jit_provision_user
from farna.settings import Settings

_PROVIDER_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OTHER_ORG = uuid.UUID("00000000-0000-0000-0000-000000000009")
_SUBJECT = "corporate:subject-1"
_PROVIDER_ROW_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_PROVIDER_KEY = f"db:{_PROVIDER_ROW_ID}"


def _settings() -> Settings:
    return Settings(database_url="postgresql+asyncpg://localhost/test", secret_key="a" * 32, fernet_key="a" * 32)


def _account(sso_subject: str | None, provider_key: str | None = _PROVIDER_KEY) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="person@example.com",
        sso_subject=sso_subject,
        sso_provider_key=None if sso_subject is None else provider_key,
        auth_provider="local" if sso_subject is None else "oidc",
        is_system_admin=False,
        is_break_glass=False,
    )


async def _sign_in(account: SimpleNamespace, org_ids: set[uuid.UUID], *, member: bool) -> None:
    membership = SimpleNamespace(role="runner", deactivated_at=None) if member else None
    provider = SimpleNamespace(id=_PROVIDER_ROW_ID, provider_id="corporate", auto_provision=True, allowed_domains=["example.com"], default_role="runner", name="Corporate")
    with (
        patch("farna.auth.sso.get_account_by_email", new=AsyncMock(return_value=account)),
        patch("farna.auth.sso.get_membership_by_account_and_org", new=AsyncMock(return_value=membership)),
        patch("farna.auth.sso.get_live_for_email", new=AsyncMock(return_value=MagicMock(org_role="runner"))),
        patch("farna.auth.sso.create_membership", new=AsyncMock()),
        patch("farna.auth.sso.consume_invitation", new=AsyncMock()) as consume,
        patch("farna.auth.sso.list_account_org_ids", new=AsyncMock(return_value=org_ids)),
    ):
        try:
            await jit_provision_user(
                AsyncMock(),
                _settings(),
                account.email,
                "Person",
                "oidc",
                _SUBJECT,
                default_org_id=_PROVIDER_ORG,
                sso_provider=provider,
                email_verified=True,
            )
        except SsoLinkDeniedError:
            consume.assert_not_awaited()
            raise


@pytest.mark.parametrize(
    ("sso_subject", "org_ids", "member"),
    [
        (None, {_OTHER_ORG}, False),
        (None, {_PROVIDER_ORG, _OTHER_ORG}, True),
        (None, {_PROVIDER_ORG, _OTHER_ORG}, False),
        ("corporate:someone-else", {_PROVIDER_ORG, _OTHER_ORG}, True),
        (_SUBJECT, {_OTHER_ORG}, False),
        (None, set(), False),
    ],
    ids=["other-org-invited", "shared-live-member", "shared-removed-member", "relink-shared", "same-subject-other-org-only", "no-memberships"],
)
async def test_link_is_refused(sso_subject: str | None, org_ids: set[uuid.UUID], member: bool) -> None:
    account = _account(sso_subject)
    provider_before = account.auth_provider

    with pytest.raises(SsoLinkDeniedError) as refusal:
        await _sign_in(account, org_ids, member=member)

    assert refusal.value.account_id == account.id
    assert refusal.value.org_id == _PROVIDER_ORG
    assert account.sso_subject == sso_subject
    assert account.auth_provider == provider_before


@pytest.mark.parametrize(
    ("sso_subject", "org_ids"),
    [
        (None, {_PROVIDER_ORG}),
        ("corporate:old-subject", {_PROVIDER_ORG}),
        (_SUBJECT, {_PROVIDER_ORG, _OTHER_ORG}),
        (_SUBJECT, set()),
    ],
    ids=["password-to-sso-migration", "relink-own-org-only", "already-linked-shared", "already-linked-no-memberships"],
)
async def test_link_is_allowed(sso_subject: str | None, org_ids: set[uuid.UUID]) -> None:
    account = _account(sso_subject)

    await _sign_in(account, org_ids, member=True)

    assert account.sso_subject == _SUBJECT
    assert account.sso_provider_key == _PROVIDER_KEY
    assert account.auth_provider == "oidc"


async def _run_refused_callback(session: AsyncMock, refusal: SsoLinkDeniedError, audit: AsyncMock) -> None:
    with (
        patch.object(sso_routes, "set_rls_org", new=AsyncMock()),
        patch.object(sso_routes, "append_audit_event", new=audit),
        pytest.raises(sso_routes.SsoCallbackError),
    ):
        await sso_routes._run_sso_callback_process(
            session,
            AsyncMock(side_effect=refusal),
            log_context="oidc_callback",
            contract_tag="auth.oidc_callback",
        )


def _db_session() -> AsyncMock:
    session = AsyncMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=transaction)
    return session


async def test_refused_link_is_audited() -> None:
    audit = AsyncMock()
    refusal = SsoLinkDeniedError(org_id=_PROVIDER_ORG, account_id=uuid.uuid4())

    await _run_refused_callback(_db_session(), refusal, audit)

    assert audit.await_args.kwargs["event_type"] == "sso_link_refused"
    assert audit.await_args.kwargs["resource_id"] == refusal.account_id


async def test_refused_link_without_an_org_is_not_audited() -> None:
    audit = AsyncMock()

    await _run_refused_callback(_db_session(), SsoLinkDeniedError(), audit)

    audit.assert_not_awaited()


async def test_refused_link_survives_an_audit_failure() -> None:
    audit = AsyncMock(side_effect=RuntimeError("audit down"))

    await _run_refused_callback(_db_session(), SsoLinkDeniedError(org_id=_PROVIDER_ORG), audit)

    audit.assert_awaited_once()
