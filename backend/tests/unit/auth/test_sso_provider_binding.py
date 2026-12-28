"""An SSO link is honoured only from the provider that made it (FAR-3693)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.auth import sso
from farna.auth.sso import SsoLinkDeniedError, SsoPrivilegedLinkDeniedError, jit_provision_user
from farna.db.models.organisation import REGISTRY_ORG_ID, SYSTEM_ORG_ID
from farna.settings import Settings

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
_OTHER_ORG = uuid.UUID("00000000-0000-0000-0000-000000000009")
_ROW_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_KEY = f"db:{_ROW_ID}"
_SUBJECT = "saml:https://idp.example.com:person@example.com"
_DISCOVERY = "https://idp.example.com/.well-known/openid-configuration"
_LAST_LOGIN = datetime(2026, 1, 10, tzinfo=UTC)
_BEFORE = _LAST_LOGIN - timedelta(days=1)
_AFTER = _LAST_LOGIN + timedelta(days=1)


def _settings(**overrides: object) -> Settings:
    return Settings(database_url="postgresql+asyncpg://localhost/test", secret_key="a" * 32, fernet_key="a" * 32, **overrides)


def _env_oidc(provider_id: str, discovery_url: str = _DISCOVERY) -> str:
    return json.dumps([{"provider_id": provider_id, "client_id": "c", "client_secret": "s", "discovery_url": discovery_url}])


def _row(row_id: uuid.UUID = _ROW_ID, provider_id: str = "corporate", *, created: datetime = _BEFORE, updated: datetime = _BEFORE) -> SimpleNamespace:
    return SimpleNamespace(
        id=row_id,
        provider_id=provider_id,
        discovery_url=_DISCOVERY,
        auto_provision=True,
        allowed_domains=["example.com"],
        default_role="runner",
        name="Corporate",
        created_at=created,
        updated_at=updated,
    )


def _account(
    *,
    subject: str | None = _SUBJECT,
    key: str | None = None,
    admin: bool = False,
    break_glass: bool = False,
    last_login: datetime | None = _LAST_LOGIN,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="person@example.com",
        sso_subject=subject,
        sso_provider_key=key,
        auth_provider="saml",
        is_system_admin=admin,
        is_break_glass=break_glass,
        last_login=last_login,
    )


def _organisation_counter(tenants: int) -> AsyncMock:
    """Counts like the real query: every install also has the two reserved organisations."""
    organisations = [SYSTEM_ORG_ID, REGISTRY_ORG_ID, *(uuid.uuid4() for _ in range(tenants))]

    async def count(_session: object, *, exclude_ids: tuple[uuid.UUID, ...] = ()) -> int:
        return len([org_id for org_id in organisations if org_id not in exclude_ids])

    return AsyncMock(side_effect=count)


async def _sign_in(
    account: SimpleNamespace | None,
    *,
    provider: SimpleNamespace | None = None,
    auth_provider: str = "saml",
    org_ids: frozenset[uuid.UUID] = frozenset({_ORG}),
    tenants: int = 1,
    rows: tuple[SimpleNamespace, ...] = (),
    settings: Settings | None = None,
    membership: SimpleNamespace | None = None,
    env_provider_id: str = "",
    created: SimpleNamespace | None = None,
) -> AsyncMock:
    """Drive the real JIT path; returns the reactivation mock."""
    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    session.execute.return_value = result
    live = SimpleNamespace(role="runner", deactivated_at=None)
    with (
        patch.object(sso, "get_account_by_email", new=AsyncMock(return_value=account)),
        patch.object(sso, "create_account", new=AsyncMock(return_value=created)),
        patch.object(sso, "get_membership_by_account_and_org", new=AsyncMock(return_value=membership or live)),
        patch.object(sso, "create_membership", new=AsyncMock(return_value=live)),
        patch.object(sso, "get_live_for_email", new=AsyncMock(return_value=None)),
        patch.object(sso, "list_account_org_ids", new=AsyncMock(return_value=set(org_ids))),
        patch.object(sso, "count_organisations", new=_organisation_counter(tenants)),
        patch.object(sso, "set_rls_org", new=AsyncMock()),
        patch.object(sso, "reactivate_membership", new=AsyncMock()) as reactivate,
    ):
        await jit_provision_user(
            session,
            settings or _settings(),
            "person@example.com",
            "Person",
            auth_provider,
            _SUBJECT,
            default_org_id=_ORG,
            sso_provider=provider,
            email_verified=True,
            env_provider_id=env_provider_id,
        )
    return reactivate


@pytest.mark.parametrize("admin", [True, False], ids=["system-admin", "shared-member"])
async def test_matching_subject_from_another_provider_is_refused(admin: bool) -> None:
    account = _account(key=f"db:{uuid.uuid4()}", admin=admin)
    original = account.sso_provider_key
    both = frozenset({_ORG, _OTHER_ORG})

    with pytest.raises(SsoLinkDeniedError):
        await _sign_in(account, provider=_row(), org_ids=both, tenants=2)

    assert account.sso_provider_key == original


@pytest.mark.parametrize("break_glass", [True, False], ids=["break-glass", "system-admin"])
async def test_privileged_account_signs_in_through_its_own_provider(break_glass: bool) -> None:
    account = _account(key=_KEY, admin=not break_glass, break_glass=break_glass)

    await _sign_in(account, provider=_row(), tenants=3)

    assert account.sso_provider_key == _KEY


async def test_legacy_admin_link_is_adopted_when_only_one_provider_could_have_made_it() -> None:
    account = _account(admin=True)

    await _sign_in(account, provider=_row(), rows=(_row(),))

    assert account.sso_provider_key == _KEY


@pytest.mark.parametrize(
    ("tenants", "extra_rows", "settings_overrides"),
    [
        (2, (), {}),
        (1, (uuid.UUID("00000000-0000-0000-0000-0000000000b2"),), {}),
        (1, (), {"saml_enabled": True, "saml_idp_metadata_xml": "<x/>"}),
        (1, (), {"saml_enabled": True, "saml_idp_metadata_url": "https://idp.example.com/metadata"}),
    ],
    ids=["second-organisation", "second-provider", "env-saml-xml", "env-saml-url"],
)
async def test_legacy_admin_link_is_refused_when_the_issuer_is_ambiguous(tenants: int, extra_rows: tuple[uuid.UUID, ...], settings_overrides: dict[str, object]) -> None:
    account = _account(admin=True)
    rows = (_row(), *(_row(row_id) for row_id in extra_rows))

    with pytest.raises(SsoPrivilegedLinkDeniedError):
        await _sign_in(account, provider=_row(), rows=rows, tenants=tenants, settings=_settings(**settings_overrides))

    assert account.sso_provider_key is None


@pytest.mark.parametrize(
    ("created", "updated", "last_login"),
    [(_AFTER, _AFTER, _LAST_LOGIN), (_BEFORE, _AFTER, _LAST_LOGIN), (_BEFORE, _BEFORE, None)],
    ids=["created-since-last-sign-in", "changed-since-last-sign-in", "never-signed-in"],
)
async def test_legacy_admin_link_is_not_adopted_by_a_replaced_or_changed_provider(created: datetime, updated: datetime, last_login: datetime | None) -> None:
    account = _account(admin=True, last_login=last_login)
    row = _row(created=created, updated=updated)

    with pytest.raises(SsoPrivilegedLinkDeniedError):
        await _sign_in(account, provider=row, rows=(row,))

    assert account.sso_provider_key is None


async def test_revoked_link_is_not_adopted_again() -> None:
    account = _account(key="revoked", admin=True)

    with pytest.raises(SsoPrivilegedLinkDeniedError):
        await _sign_in(account, provider=_row(), rows=(_row(),))

    assert account.sso_provider_key == "revoked"


async def test_env_entry_copied_into_the_database_counts_as_one_provider() -> None:
    account = _account(admin=True)

    await _sign_in(account, provider=_row(), rows=(_row(),), auth_provider="oidc", settings=_settings(oidc_providers=_env_oidc("corporate")))

    assert account.sso_provider_key == _KEY


async def test_env_entry_with_its_own_discovery_url_is_a_second_provider() -> None:
    account = _account(admin=True)
    settings = _settings(oidc_providers=_env_oidc("corporate", "https://elsewhere.example.com/.well-known/openid-configuration"))

    with pytest.raises(SsoPrivilegedLinkDeniedError):
        await _sign_in(account, provider=_row(), rows=(_row(),), auth_provider="oidc", settings=settings)


@pytest.mark.parametrize(
    ("auth_provider", "env_provider_id", "settings_overrides", "expected"),
    [
        ("oidc", "google", {"oidc_providers": _env_oidc("google")}, "env:oidc:google"),
        ("saml", "", {"saml_enabled": True, "saml_idp_metadata_xml": "<x/>"}, "env:saml"),
    ],
    ids=["oidc", "saml"],
)
async def test_env_provider_adopts_and_records_its_own_identity(auth_provider: str, env_provider_id: str, settings_overrides: dict[str, object], expected: str) -> None:
    account = _account(admin=True)

    await _sign_in(account, auth_provider=auth_provider, env_provider_id=env_provider_id, settings=_settings(**settings_overrides))

    assert account.sso_provider_key == expected


async def test_database_provider_cannot_pose_as_the_env_provider_it_shadows() -> None:
    account = _account(key="env:oidc:corporate", admin=True)

    with pytest.raises(SsoPrivilegedLinkDeniedError):
        await _sign_in(account, provider=_row(), auth_provider="oidc")


async def test_new_account_records_its_provider() -> None:
    created = _account(subject=None)

    await _sign_in(None, provider=_row(), created=created)

    assert created.sso_subject == _SUBJECT
    assert created.sso_provider_key == _KEY


def _tombstone() -> SimpleNamespace:
    return SimpleNamespace(role="admin", deactivated_at=datetime.now(UTC))


@pytest.mark.parametrize("break_glass", [True, False], ids=["break-glass", "system-admin"])
async def test_sso_does_not_reactivate_a_privileged_membership(break_glass: bool) -> None:
    account = _account(key="env:saml", admin=not break_glass, break_glass=break_glass)

    with pytest.raises(SsoPrivilegedLinkDeniedError) as refusal:
        await _sign_in(account, membership=_tombstone())

    assert refusal.value.account_id == account.id
    assert refusal.value.org_id == _ORG


async def test_sso_still_reactivates_an_ordinary_membership() -> None:
    reactivate = await _sign_in(_account(), membership=_tombstone())

    reactivate.assert_awaited_once()


async def test_oidc_callback_passes_the_env_provider_slug() -> None:
    provision = AsyncMock(return_value=(MagicMock(), _ORG, "runner"))
    with patch.object(sso, "jit_provision_user", new=provision):
        await sso._oidc_jit_provision(AsyncMock(), _settings(), "p@example.com", "P", "google:1", None, None, {}, "google")

    assert provision.await_args.kwargs["env_provider_id"] == "google"
