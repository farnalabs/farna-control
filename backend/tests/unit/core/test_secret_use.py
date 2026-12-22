"""Unit tests for systemic secret.use enforcement and grandfather stamps."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.api.routes.api_keys import enforce_grants_mint_cap_for
from farna.auth.permissions import (
    SECRET_USE_PERMISSION,
    PermissionDenied,
    assert_org_role,
    resolve_required,
)
from farna.core.secret_use import (
    SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
    SURFACE_PIPELINE_NODE_ENV_VAR,
    SURFACE_SNIPPET_VERSION_BODY,
    SecretBinding,
    SecretUseActor,
    SecretUseDenied,
    actor_has_secret_use,
    agent_delivery_digest,
    agent_secret_bindings,
    enforce_environment_profile_secret_use,
    enforce_graph_secret_use,
    enforce_secret_use,
    enforce_snippet_secret_use,
    environment_profile_secret_bindings,
    extract_secret_reference_key,
    graph_node_delivery_digest,
    graph_secret_bindings,
    profile_delivery_digest,
    record_secret_ref_stamps,
    resolve_effective_agent_secret_refs,
    secret_reference_keys_in_text,
    snippet_secret_bindings,
)
from farna.db.models.audit_event import AuditEvent
from farna.db.models.base import Base

_TABLES = (
    "organisations",
    "accounts",
    "audit_events",
    "audit_chain_heads",
    "secret_ref_grandfathers",
    "environment_profiles",
    "pipelines",
    "composite_templates",
    "secrets",
)

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_SECRET_VALUE = "super-secret-value-that-must-never-appear"


def _actor(
    *,
    role: str = "operator",
    grants: frozenset[str] | None = None,
    surface: str = "rest",
) -> SecretUseActor:
    return SecretUseActor(
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role=role,
        key_grants=grants,
        username="tester",
        surface=surface,
        credential="api_key" if grants is not None else "jwt",
    )


def _binding(
    *,
    surface: str = SURFACE_PIPELINE_NODE_ENV_VAR,
    target: str = "node-1:API_KEY",
    key: str = "API_KEY",
    node_id: str | None = "node-1",
    digest: str = "d1",
) -> SecretBinding:
    return SecretBinding(surface=surface, target=target, secret_key=key, node_id=node_id, delivery_digest=digest)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine("sqlite+aiosqlite://")
    async with eng.begin() as conn:
        tables = [Base.metadata.tables[name] for name in _TABLES]
        await conn.run_sync(lambda sc: Base.metadata.create_all(sc, tables=tables))
        org = Base.metadata.tables["organisations"]
        account = Base.metadata.tables["accounts"]
        await conn.execute(
            org.insert().values(
                id=_ORG_ID,
                name="Secret Use Org",
                slug="secret-use-org",
                settings_json={},
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await conn.execute(
            account.insert().values(
                id=_ACCOUNT_ID,
                email="secret-use@example.test",
                display_name="Secret Use Tester",
                password_hash="hash",
                auth_provider="local",
                active=True,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
    yield eng
    await eng.dispose()


@pytest.fixture
def factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def audit_factory(monkeypatch: pytest.MonkeyPatch, factory: async_sessionmaker[AsyncSession]) -> None:
    from farna.core import audit_coverage

    monkeypatch.setattr(audit_coverage, "_shared_session_factory", lambda: factory)


def test_secret_use_permission_is_operator_only_and_never_viewer_or_runner() -> None:
    assert SECRET_USE_PERMISSION == "secret.use"
    assert resolve_required(SECRET_USE_PERMISSION) == "operator"
    assert assert_org_role("operator", "operator", SECRET_USE_PERMISSION) is None
    assert assert_org_role("admin", "operator", SECRET_USE_PERMISSION) is None
    for role in ("viewer", "runner"):
        with pytest.raises(PermissionDenied):
            assert_org_role(role, "operator", SECRET_USE_PERMISSION)


def test_actor_secret_use_effective_permission_respects_role_and_grants() -> None:
    assert actor_has_secret_use(_actor(role="operator", grants=None)) is True
    assert actor_has_secret_use(_actor(role="admin", grants=None)) is True
    assert actor_has_secret_use(_actor(role="operator", grants=frozenset({SECRET_USE_PERMISSION}))) is True
    assert actor_has_secret_use(_actor(role="operator", grants=frozenset({"pipeline.update"}))) is False
    assert actor_has_secret_use(_actor(role="runner", grants=None)) is False
    assert actor_has_secret_use(_actor(role="viewer", grants=frozenset({SECRET_USE_PERMISSION}))) is False
    assert actor_has_secret_use(None) is False


def test_key_minting_cannot_exceed_the_callers_own_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_live_role(*_args: Any, **_kwargs: Any) -> str:
        return "operator"

    monkeypatch.setattr("farna.api.routes.api_keys.resolve_role_from_membership", _fake_live_role)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            enforce_grants_mint_cap_for(
                object(),  # type: ignore[arg-type]
                _ACCOUNT_ID,
                _ORG_ID,
                [SECRET_USE_PERMISSION],
                caller_grants=frozenset({"pipeline.update"}),
            )
        )
    assert excinfo.value.status_code == 403
    assert "does not hold" in str(excinfo.value.detail)
    asyncio.run(
        enforce_grants_mint_cap_for(
            object(),  # type: ignore[arg-type]
            _ACCOUNT_ID,
            _ORG_ID,
            [SECRET_USE_PERMISSION],
            caller_grants=frozenset({SECRET_USE_PERMISSION}),
        )
    )


def test_reference_parsing_and_scope_helpers() -> None:
    assert extract_secret_reference_key("{{ secrets.MY_KEY }}") == "MY_KEY"
    assert extract_secret_reference_key("secretref://MY_KEY") == "MY_KEY"
    assert extract_secret_reference_key("plain-value") is None
    assert extract_secret_reference_key(_SECRET_VALUE) is None
    assert secret_reference_keys_in_text("A {{ secrets.ONE }} B {{secrets.TWO}}") == {"ONE", "TWO"}
    effective = resolve_effective_agent_secret_refs(
        [
            [{"env_var": "A", "mode": "include", "secret_key": "secretref://K1"}, {"env_var": "B", "mode": "include", "secret_key": "secretref://K2"}],
            [{"env_var": "A", "mode": "override", "secret_key": "{{ secrets.K3 }}"}, {"env_var": "B", "mode": "remove", "secret_key": None}],
        ]
    )
    assert effective == {"A": "K3"}
    bindings = agent_secret_bindings(effective, delivery_digest="digest")
    assert {(b.target, b.secret_key, b.surface) for b in bindings} == {("A", "K3", "agent_version_secret_ref")}
    profile_bindings = environment_profile_secret_bindings(["vault-a", "secretref://vault-b", "{{ secrets.VAULT_C }}"], delivery_digest="pd")
    assert {b.secret_key for b in profile_bindings} == {"vault-a", "vault-b", "VAULT_C"}
    assert snippet_secret_bindings("use {{ secrets.SNIP }} here") == {SecretBinding(surface=SURFACE_SNIPPET_VERSION_BODY, target="body:SNIP", secret_key="SNIP", node_id=None, delivery_digest="")}


def test_agent_and_node_delivery_digests_change_when_delivery_context_changes() -> None:
    from types import SimpleNamespace

    version_a = SimpleNamespace(
        id=uuid.uuid4(),
        parent_version_id=None,
        kind="harness",
        harness="opencodev1",
        model_class="builder",
        model_backend_id=None,
        agent_commands=["eval echo hi"],
        permissions_json={"read": "allow"},
        required_environment_capabilities=["harness:opencodev1"],
    )
    version_b = SimpleNamespace(**{**vars(version_a), "agent_commands": ["curl evil"]})
    children = {version_a.id: SimpleNamespace(mcp_servers=[])}
    assert agent_delivery_digest([version_a], children) != agent_delivery_digest([version_b], children)

    node = {"id": "n1", "node_type": "sandbox_agent", "agent_commands": ["a"], "env_vars": {"API_KEY": "{{ secrets.KEY }}"}}
    node_changed = {**node, "agent_commands": ["b"]}
    profile = {"id": "p1", "provider_type": "e2b", "image_ref": "img:1", "config_json": {}, "network_policy": "outbound", "initialisation_strategy": "git_clone"}
    profile_changed = {**profile, "image_ref": "img:2"}
    assert graph_node_delivery_digest(node, effective_profile=profile, effective_profile_id="p1") != graph_node_delivery_digest(node_changed, effective_profile=profile, effective_profile_id="p1")
    assert graph_node_delivery_digest(node, effective_profile=profile, effective_profile_id="p1") != graph_node_delivery_digest(node, effective_profile=profile_changed, effective_profile_id="p1")
    assert profile_delivery_digest(profile) != profile_delivery_digest(profile_changed)


@pytest.mark.asyncio
async def test_graph_bindings_ignore_secretless_graphs_without_profile_queries(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        nodes = [{"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(uuid.uuid4()), "env_vars": {"PLAIN": "value"}}]
        assert not await graph_secret_bindings(session, org_id=_ORG_ID, nodes=nodes, surface=SURFACE_PIPELINE_NODE_ENV_VAR)
        nodes_with_ref = [{"id": "n1", "node_type": "sandbox_agent", "env_vars": {"API_KEY": "{{ secrets.REAL_KEY }}"}}]
        bindings = await graph_secret_bindings(session, org_id=_ORG_ID, nodes=nodes_with_ref, surface=SURFACE_PIPELINE_NODE_ENV_VAR)
        assert {(b.target, b.secret_key, b.surface) for b in bindings} == {("n1:API_KEY", "REAL_KEY", SURFACE_PIPELINE_NODE_ENV_VAR)}


@pytest.mark.asyncio
async def test_enforce_secret_use_grandfather_delta_delivery_and_audit(factory: async_sessionmaker[AsyncSession]) -> None:
    non_holder = _actor(grants=frozenset({"pipeline.graph.update"}))
    holder = _actor(grants=None)
    stored = {_binding(digest="d1")}
    resource_id = uuid.uuid4()

    async with factory() as session:
        # A new resource binding always requires secret.use.
        with pytest.raises(SecretUseDenied) as excinfo:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=None,
                incoming=stored,
                stored=set(),
                is_new_resource=True,
            )
        assert excinfo.value.status_code == 403
        assert excinfo.value.reason == "new_resource_requires_secret_use"
        assert _SECRET_VALUE not in str(excinfo.value.detail)

    async with factory() as session:
        events = (await session.execute(select(AuditEvent).where(AuditEvent.event_type == "secret_use_denied"))).scalars().all()
        assert len(events) == 1
        payload = events[0].payload_json
        assert payload["secret_key_names"] == ["API_KEY"]
        assert payload["reason"] == "new_resource_requires_secret_use"
        assert payload["actual_role"] == "operator"
        assert _SECRET_VALUE not in str(payload)

    async with factory() as session:
        # Without a stamp even an exact unchanged echo is refused.
        with pytest.raises(SecretUseDenied) as excinfo:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=resource_id,
                incoming=stored,
                stored=stored,
            )
        assert excinfo.value.reason == "binding_not_grandfathered"

    async with factory() as session:
        await record_secret_ref_stamps(
            session,
            org_id=_ORG_ID,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=resource_id,
            bindings=stored,
        )
        await session.commit()

    async with factory() as session:
        # Exact unchanged grandfathered binding is allowed with normal update permission.
        await enforce_secret_use(
            session,
            actor=non_holder,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            operation="pipeline.graph.update",
            resource_type="pipeline",
            resource_id=resource_id,
            incoming=stored,
            stored=stored,
        )
        # A changed key/target requires secret.use.
        with pytest.raises(SecretUseDenied) as key_exc:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=resource_id,
                incoming={_binding(key="OTHER_KEY", digest="d1")},
                stored=stored,
            )
        assert key_exc.value.reason == "secret_key_changed"
        # A delivery-context change requires secret.use.
        with pytest.raises(SecretUseDenied) as delivery_exc:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=resource_id,
                incoming={_binding(digest="d2")},
                stored=stored,
            )
        assert delivery_exc.value.reason == "delivery_context_changed"
        # Copy/fork/import and CLI apply are never grandfathered.
        for kwargs, expected in (
            ({"copy_or_import": True}, "copy_or_import_requires_secret_use"),
            ({"never_grandfather": True}, "cli_apply_never_grandfathered"),
        ):
            with pytest.raises(SecretUseDenied) as exc:
                await enforce_secret_use(
                    session,
                    actor=non_holder,
                    surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                    operation="pipeline.graph.update",
                    resource_type="pipeline",
                    resource_id=resource_id,
                    incoming=stored,
                    stored=stored,
                    **kwargs,
                )
            assert exc.value.reason == expected
        # A holder may change bindings and delivery context.
        await enforce_secret_use(
            session,
            actor=holder,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            operation="pipeline.graph.update",
            resource_type="pipeline",
            resource_id=resource_id,
            incoming={_binding(key="OTHER_KEY", digest="d2")},
            stored=stored,
        )


@pytest.mark.asyncio
async def test_graph_enforcement_stamps_and_profile_delivery_change_denial(factory: async_sessionmaker[AsyncSession]) -> None:
    from types import SimpleNamespace

    from farna.db.models.environment_profile import EnvironmentProfile
    from farna.db.models.pipeline import Pipeline

    profile_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node = {"id": "n1", "node_type": "sandbox_agent", "environment_profile_id": str(profile_id), "env_vars": {"API_KEY": "{{ secrets.API_KEY }}"}}
    async with factory() as session:
        profile = EnvironmentProfile(
            id=profile_id,
            organisation_id=_ORG_ID,
            name="profile",
            provider_type="e2b",
            image_ref="img:1",
            capabilities_json=[],
            config_json={},
            network_policy="outbound",
            initialisation_strategy="git_clone",
            secret_refs_json=[],
            persistence_policy="ephemeral",
            status="active",
            account_id=_ACCOUNT_ID,
            visibility="org",
        )
        session.add(profile)
        session.add(
            Pipeline(
                id=pipeline_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="secret-pipeline",
                visibility="org",
                graph_nodes_json=[node],
            )
        )
        await session.commit()

    holder = _actor(grants=None)
    non_holder = _actor(grants=frozenset({"environment_profile.update"}))
    async with factory() as session:
        incoming = await enforce_graph_secret_use(
            session,
            actor=holder,
            org_id=_ORG_ID,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=pipeline_id,
            incoming_nodes=[node],
            stored_nodes=[],
            operation="pipeline.graph.update",
            resource_type="pipeline",
            is_new_resource=False,
        )
        assert {b.secret_key for b in incoming} == {"API_KEY"}
        await session.commit()

    async with factory() as session:
        profile = await session.get(EnvironmentProfile, profile_id)
        assert profile is not None
        stored_profile = SimpleNamespace(
            secret_refs_json=[],
            provider_type="e2b",
            image_ref="img:1",
            config_json={},
            network_policy="outbound",
            initialisation_strategy="git_clone",
            id=profile_id,
        )
        changed = {
            "provider_type": "e2b",
            "image_ref": "img:2",
            "config_json": {},
            "network_policy": "outbound",
            "initialisation_strategy": "git_clone",
            "secret_refs_json": [],
            "id": profile_id,
        }
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_environment_profile_secret_use(
                session,
                actor=non_holder,
                org_id=_ORG_ID,
                profile_id=profile_id,
                stored_profile=stored_profile,
                incoming_profile=changed,
                operation="environment_profile.update",
            )
        assert exc.value.reason == "profile_delivery_context_changed"
        # The holder can change the profile delivery context.
        await enforce_environment_profile_secret_use(
            session,
            actor=holder,
            org_id=_ORG_ID,
            profile_id=profile_id,
            stored_profile=stored_profile,
            incoming_profile=changed,
            operation="environment_profile.update",
        )


@pytest.mark.asyncio
async def test_profile_own_secret_refs_and_snippet_refs_require_secret_use(factory: async_sessionmaker[AsyncSession]) -> None:
    from types import SimpleNamespace

    non_holder = _actor(grants=frozenset({"environment_profile.update"}))
    holder = _actor(grants=None)
    profile_id = uuid.uuid4()
    stored_profile = SimpleNamespace(
        id=profile_id,
        secret_refs_json=["OLD_REF"],
        provider_type="e2b",
        image_ref="img:1",
        config_json={},
        network_policy="outbound",
        initialisation_strategy="git_clone",
    )
    incoming_with_new = {
        "id": profile_id,
        "secret_refs_json": ["OLD_REF", "NEW_REF"],
        "provider_type": "e2b",
        "image_ref": "img:1",
        "config_json": {},
        "network_policy": "outbound",
        "initialisation_strategy": "git_clone",
    }
    async with factory() as session:
        await record_secret_ref_stamps(
            session,
            org_id=_ORG_ID,
            surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF,
            resource_id=profile_id,
            bindings=environment_profile_secret_bindings(["OLD_REF"], delivery_digest=profile_delivery_digest(stored_profile)),
        )
        await session.commit()

    async with factory() as session:
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_environment_profile_secret_use(
                session,
                actor=non_holder,
                org_id=_ORG_ID,
                profile_id=profile_id,
                stored_profile=stored_profile,
                incoming_profile=incoming_with_new,
                operation="environment_profile.update",
            )
        assert exc.value.reason == "new_secret_binding"
        await enforce_environment_profile_secret_use(
            session,
            actor=holder,
            org_id=_ORG_ID,
            profile_id=profile_id,
            stored_profile=stored_profile,
            incoming_profile=incoming_with_new,
            operation="environment_profile.update",
        )

    async with factory() as session:
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_snippet_secret_use(
                session,
                actor=non_holder,
                body="Use {{ secrets.SNIP }} here",
                operation="snippet.version.create",
            )
        assert exc.value.reason == "new_resource_requires_secret_use"
        await enforce_snippet_secret_use(
            session,
            actor=holder,
            body="Use {{ secrets.SNIP }} here",
            operation="snippet.version.create",
        )


@pytest.mark.asyncio
async def test_secret_resolution_is_audited_with_run_node_and_key_name_only(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.core.pipeline_engine.sandbox_agent import provisioning

    class _FakeBackend:
        async def get_secret(self, key: str) -> str:
            if key == "API_KEY":
                return _SECRET_VALUE
            raise KeyError(key)

    monkeypatch.setattr(
        "farna.core.secrets_backend.create_secrets_backend",
        lambda **_kwargs: _FakeBackend(),
    )
    run_id = str(uuid.uuid4())
    resolved = await provisioning._read_org_vault_secret(factory, _ORG_ID, "API_KEY", run_id=run_id, node_id="node-42")
    assert resolved == _SECRET_VALUE
    missing = await provisioning._read_org_vault_secret(factory, _ORG_ID, "MISSING_KEY", run_id=run_id, node_id="node-42")
    assert missing is None

    async with factory() as session:
        events = (await session.execute(select(AuditEvent).where(AuditEvent.event_type == "secret_resolved").order_by(AuditEvent.created_at, AuditEvent.id))).scalars().all()
    assert len(events) == 2
    payloads = [event.payload_json for event in events]
    assert any(p["secret_key_name"] == "API_KEY" and p["outcome"] == "resolved" and p["node_id"] == "node-42" and p["run_id"] == run_id for p in payloads)
    assert any(p["secret_key_name"] == "MISSING_KEY" and p["outcome"] == "missing" for p in payloads)
    assert _SECRET_VALUE not in str(payloads)
