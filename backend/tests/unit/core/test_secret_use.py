"""Unit tests for systemic secret.use enforcement and grandfather stamps."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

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
from farna.core import secret_use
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
    record_graph_secret_ref_stamps,
    record_secret_ref_stamps,
    resolve_effective_agent_secret_refs,
    secret_reference_keys_in_text,
    snippet_secret_bindings,
)
from farna.db.models.audit_event import AuditEvent
from farna.db.models.base import Base
from farna.db.models.secret_ref_grandfather import SecretRefGrandfather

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
    "agents",
    "agent_versions",
    "agent_version_secret_refs",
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
                workspace_id=uuid.uuid4(),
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


def test_reference_and_binding_helper_edge_branches() -> None:
    from types import SimpleNamespace

    assert extract_secret_reference_key(None) is None
    assert extract_secret_reference_key(123) is None
    assert extract_secret_reference_key("secretref://") is None
    assert extract_secret_reference_key("secretref://bad key") is None
    assert not secret_reference_keys_in_text(None)
    effective = resolve_effective_agent_secret_refs(
        [
            [{"env_var": "", "secret_key": "secretref://X"}, {"env_var": "A", "secret_key": "not-a-ref"}],
            [SimpleNamespace(env_var="B", mode=None, secret_key="secretref://ROW_OBJ")],
        ]
    )
    assert effective == {"B": "ROW_OBJ"}
    assert secret_use.profile_delivery_payload(None) is None
    assert environment_profile_secret_bindings([None, "", "  ", 123, "OK"], delivery_digest="d") == {_binding(surface=SURFACE_ENVIRONMENT_PROFILE_SECRET_REF, target="OK", key="OK", node_id=None, digest="d")}
    assert secret_use._normalise_profile_id(uuid.uuid4()) is not None
    assert secret_use._normalise_profile_id("not-a-uuid") is None


@pytest.mark.asyncio
async def test_graph_bindings_skip_malformed_nodes_and_plain_values(factory: async_sessionmaker[AsyncSession]) -> None:
    nodes = [
        "not-a-node",
        {"id": "n1", "environment_profile_id": "not-a-uuid", "env_vars": ["not-a-dict"]},
        {"id": "n2", "environment_profile_id": uuid.uuid4(), "env_vars": {"PLAIN": "value", "REF": "{{ secrets.KEY }}"}},
    ]
    async with factory() as session:
        bindings = await graph_secret_bindings(session, org_id=_ORG_ID, nodes=nodes, surface=SURFACE_PIPELINE_NODE_ENV_VAR)
    assert {(b.target, b.secret_key) for b in bindings} == {("n2:REF", "KEY")}


@pytest.mark.asyncio
async def test_enforce_secret_use_target_change_actor_none_and_always_required(factory: async_sessionmaker[AsyncSession]) -> None:
    non_holder = _actor(grants=frozenset({"pipeline.graph.update"}))
    stored = {_binding(target="node-1:API_KEY", key="API_KEY")}
    incoming_target = {_binding(target="node-2:API_KEY", key="API_KEY")}
    async with factory() as session:
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=uuid.uuid4(),
                incoming=incoming_target,
                stored=stored,
            )
        assert exc.value.reason == "secret_target_changed"
        with pytest.raises(SecretUseDenied) as no_ctx:
            await enforce_secret_use(
                session,
                actor=None,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=None,
                incoming=stored,
                stored=set(),
                is_new_resource=True,
            )
        assert no_ctx.value.reason == "new_resource_requires_secret_use"
        with pytest.raises(SecretUseDenied) as no_stamp:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="pipeline.graph.update",
                resource_type="pipeline",
                resource_id=None,
                incoming=stored,
                stored=stored,
            )
        assert no_stamp.value.reason == "binding_not_grandfathered"
        with pytest.raises(SecretUseDenied) as always:
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="publish",
                resource_type="pipeline",
                resource_id=uuid.uuid4(),
                incoming=stored,
                stored=stored,
                always_required_reason="publish_requires_secret_use",
            )
        assert always.value.reason == "publish_requires_secret_use"


@pytest.mark.asyncio
async def test_audit_denial_and_stamp_failure_branches(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor_no_account = SecretUseActor(
        organisation_id=_ORG_ID,
        account_id=None,
        org_role="operator",
        key_grants=frozenset({"pipeline.graph.update"}),
        surface="rest",
        credential="api_key",
    )
    binding = _binding()
    await secret_use._append_secret_use_denied(
        None,
        surface=SURFACE_PIPELINE_NODE_ENV_VAR,
        operation="op",
        resource_type="pipeline",
        resource_id=None,
        reason="new_secret_binding",
        bindings=[binding],
        audit_context=None,
    )
    await secret_use._append_secret_use_denied(
        actor_no_account,
        surface=SURFACE_PIPELINE_NODE_ENV_VAR,
        operation="op",
        resource_type="pipeline",
        resource_id=None,
        reason="new_secret_binding",
        bindings=[binding],
        audit_context=None,
    )

    from farna.core import audit_coverage

    async def _cancel_gen(*_args: Any, **_kwargs: Any):
        raise asyncio.CancelledError
        yield  # pragma: no cover

    monkeypatch.setattr(audit_coverage, "audit_session", _cancel_gen)
    with pytest.raises(asyncio.CancelledError):
        await secret_use._append_secret_use_denied(
            actor_no_account,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            operation="op",
            resource_type="pipeline",
            resource_id=None,
            reason="new_secret_binding",
            bindings=[binding],
            audit_context=None,
        )

    async def _error_gen(*_args: Any, **_kwargs: Any):
        raise RuntimeError("audit down")
        yield  # pragma: no cover

    monkeypatch.setattr(audit_coverage, "audit_session", _error_gen)
    await secret_use._append_secret_use_denied(
        actor_no_account,
        surface=SURFACE_PIPELINE_NODE_ENV_VAR,
        operation="op",
        resource_type="pipeline",
        resource_id=None,
        reason="new_secret_binding",
        bindings=[binding],
        audit_context=None,
    )

    failing_session = AsyncMock()
    failing_session.execute = AsyncMock(side_effect=RuntimeError("db down"))
    non_holder = _actor(grants=frozenset({"pipeline.graph.update"}))
    with pytest.raises(SecretUseDenied) as exc:
        await enforce_secret_use(
            failing_session,
            actor=non_holder,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            operation="pipeline.graph.update",
            resource_type="pipeline",
            resource_id=uuid.uuid4(),
            incoming={binding},
            stored={binding},
        )
    assert exc.value.reason == "binding_not_grandfathered"
    with pytest.raises(SecretUseDenied):
        await enforce_secret_use(
            failing_session,
            actor=non_holder,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            operation="pipeline.graph.update",
            resource_type="pipeline",
            resource_id=uuid.uuid4(),
            incoming={binding},
            stored={binding},
        )
    await record_secret_ref_stamps(failing_session, org_id=_ORG_ID, surface=SURFACE_PIPELINE_NODE_ENV_VAR, resource_id=None, bindings={binding})
    await record_secret_ref_stamps(failing_session, org_id=_ORG_ID, surface=SURFACE_PIPELINE_NODE_ENV_VAR, resource_id=uuid.uuid4(), bindings={binding})

    async with factory() as session:
        resource_id = uuid.uuid4()
        await record_secret_ref_stamps(
            session,
            org_id=_ORG_ID,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=resource_id,
            bindings={binding},
        )
        await session.commit()
    async with factory() as session:
        await record_secret_ref_stamps(
            session,
            org_id=_ORG_ID,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=resource_id,
            bindings=set(),
        )
        await session.commit()
        remaining = (
            (
                await session.execute(
                    select(SecretRefGrandfather).where(
                        SecretRefGrandfather.organisation_id == _ORG_ID,
                        SecretRefGrandfather.resource_id == resource_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert not remaining


@pytest.mark.asyncio
async def test_record_graph_stamps_noops_and_dependent_graph_branches(factory: async_sessionmaker[AsyncSession]) -> None:
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.pipeline import Pipeline

    await secret_use.record_graph_secret_ref_stamps(AsyncMock(), org_id=_ORG_ID, surface=SURFACE_PIPELINE_NODE_ENV_VAR, resource_id=None, nodes=[])
    async with factory() as session:
        await record_graph_secret_ref_stamps(
            session,
            org_id=_ORG_ID,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=uuid.uuid4(),
            nodes=[{"id": "n", "env_vars": {"PLAIN": "x"}}],
        )

    profile_id = uuid.uuid4()
    other_profile = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            Pipeline(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="malformed-pipeline",
                graph_nodes_json="not-a-list",
                environment_profile_id=profile_id,
                workspace_id=uuid.uuid4(),
            )
        )
        session.add(
            Pipeline(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="dependent-pipeline",
                environment_profile_id=profile_id,
                graph_nodes_json=[
                    "not-a-node",
                    {"id": "no-env", "env_vars": "bad"},
                    {"id": "other-profile", "environment_profile_id": str(other_profile), "env_vars": {"X": "{{ secrets.OTHER }}"}},
                    {"id": "matching", "environment_profile_id": str(profile_id), "env_vars": {"A": "plain", "B": "{{ secrets.DEP_KEY }}"}},
                    {"id": "default-profile", "env_vars": {"C": "{{ secrets.DEFAULT_KEY }}"}},
                ],
                workspace_id=uuid.uuid4(),
            )
        )
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="malformed-template",
                sub_pipeline_graph_json="not-a-dict",
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="template-bad-nodes",
                sub_pipeline_graph_json={"nodes": "not-a-list"},
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="template-dependent",
                sub_pipeline_graph_json={
                    "nodes": [
                        "not-a-node",
                        {"id": "wrong", "environment_profile_id": str(other_profile), "env_vars": {"X": "{{ secrets.NO }}"}},
                        {"id": "no-env", "environment_profile_id": str(profile_id), "env_vars": "bad"},
                        {"id": "match", "environment_profile_id": str(profile_id), "env_vars": {"A": "plain", "B": "{{ secrets.TEMPLATE_DEP }}"}},
                    ]
                },
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
    async with factory() as session:
        keys = await secret_use._dependent_graph_secret_keys(session, org_id=_ORG_ID, profile_id=profile_id)
    assert keys == {"DEP_KEY", "DEFAULT_KEY", "TEMPLATE_DEP"}

    from types import SimpleNamespace

    stored_profile = SimpleNamespace(
        id=profile_id,
        secret_refs_json=[],
        provider_type="e2b",
        image_ref="img:1",
        config_json={},
        network_policy="outbound",
        initialisation_strategy="git_clone",
    )
    incoming = {
        "id": profile_id,
        "secret_refs_json": [],
        "provider_type": "e2b",
        "image_ref": "img:2",
        "config_json": {},
        "network_policy": "outbound",
        "initialisation_strategy": "git_clone",
    }
    async with factory() as session:
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_environment_profile_secret_use(
                session,
                actor=None,
                org_id=_ORG_ID,
                profile_id=profile_id,
                stored_profile=stored_profile,
                incoming_profile=incoming,
                operation="environment_profile.update",
            )
        assert exc.value.reason == "profile_delivery_context_changed"


@pytest.mark.asyncio
async def test_profile_delivery_change_with_stamped_refs_and_no_dependents_allows_non_holder(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from types import SimpleNamespace

    profile_id = uuid.uuid4()
    stored_profile = SimpleNamespace(
        id=profile_id,
        secret_refs_json=["OWN_REF"],
        provider_type="e2b",
        image_ref="img:1",
        config_json={},
        network_policy="outbound",
        initialisation_strategy="git_clone",
    )
    incoming = {
        "id": profile_id,
        "secret_refs_json": ["OWN_REF"],
        "provider_type": "e2b",
        "image_ref": "img:2",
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
            bindings=environment_profile_secret_bindings(["OWN_REF"], delivery_digest=profile_delivery_digest(stored_profile)),
        )
        await session.commit()
    non_holder = _actor(grants=frozenset({"environment_profile.update"}))
    async with factory() as session:
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_environment_profile_secret_use(
                session,
                actor=non_holder,
                org_id=_ORG_ID,
                profile_id=profile_id,
                stored_profile=stored_profile,
                incoming_profile=incoming,
                operation="environment_profile.update",
            )
        assert exc.value.reason == "delivery_context_changed"


@pytest.mark.asyncio
async def test_audit_secret_resolution_failure_branches_and_provisioning_edges(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with factory() as session:
        await secret_use.audit_secret_resolution(
            session,
            org_id=_ORG_ID,
            run_id=None,
            node_id=None,
            secret_key="K",
            outcome="missing",
        )
        await session.commit()
        events = (await session.execute(select(AuditEvent).where(AuditEvent.event_type == "secret_resolved"))).scalars().all()
        assert events[-1].resource_type == "secret"
        assert events[-1].payload_json["secret_key_name"] == "K"

    async def _cancel(*_args: Any, **_kwargs: Any):
        raise asyncio.CancelledError

    monkeypatch.setattr(secret_use, "append_audit_event", _cancel)
    with pytest.raises(asyncio.CancelledError):
        await secret_use.audit_secret_resolution(AsyncMock(), org_id=_ORG_ID, run_id=None, node_id=None, secret_key="K", outcome="missing")

    async def _error(*_args: Any, **_kwargs: Any):
        raise RuntimeError("audit down")

    monkeypatch.setattr(secret_use, "append_audit_event", _error)
    await secret_use.audit_secret_resolution(AsyncMock(), org_id=_ORG_ID, run_id=None, node_id=None, secret_key="K", outcome="missing")

    from farna.core.pipeline_engine.sandbox_agent import provisioning

    class _ExplodingBackend:
        async def get_secret(self, _key: str) -> str:
            raise RuntimeError("backend down")

    missing_audit = AsyncMock(return_value=None)
    monkeypatch.setattr(provisioning, "audit_secret_resolution", missing_audit)
    monkeypatch.setattr("farna.core.secrets_backend.create_secrets_backend", lambda **_kwargs: _ExplodingBackend())
    assert await provisioning._read_org_vault_secret(factory, _ORG_ID, "BROKEN") is None
    assert missing_audit.await_count == 1
    assert missing_audit.await_args.kwargs["outcome"] == "missing"
    assert missing_audit.await_args.kwargs["secret_key"] == "BROKEN"

    class _MissingBackend:
        async def get_secret(self, _key: str) -> str:
            raise KeyError("missing")

    async def _failing_audit(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit down")

    monkeypatch.setattr(provisioning, "audit_secret_resolution", _failing_audit)
    monkeypatch.setattr("farna.core.secrets_backend.create_secrets_backend", lambda **_kwargs: _MissingBackend())
    assert await provisioning._read_org_vault_secret(factory, _ORG_ID, "MISSING") is None

    class _NoneBackend:
        async def get_secret(self, _key: str) -> None:
            return None

    async def _ok_audit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(provisioning, "audit_secret_resolution", _ok_audit)
    monkeypatch.setattr("farna.core.secrets_backend.create_secrets_backend", lambda **_kwargs: _NoneBackend())
    assert await provisioning._read_org_vault_secret(factory, _ORG_ID, "NONE_KEY") is None


def test_mcp_secret_use_actor_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from farna.api import mcp_server
    from farna.api.mcp_tools._farna_agents import agent_mcp_error, secret_use_actor_from_mcp

    denied = SecretUseDenied(
        "secret_use_required: test",
        surface=SURFACE_PIPELINE_NODE_ENV_VAR,
        operation="op",
        resource_type="pipeline",
        resource_id=None,
        reason="new_secret_binding",
        bindings=[_binding()],
    )
    assert agent_mcp_error(denied) == {"error": "secret_use_required", "detail": denied.detail}

    def _no_org(*_args: Any, **_kwargs: Any) -> Any:
        raise mcp_server.McpAuthContextError("no org")

    monkeypatch.setattr(mcp_server, "_ctx_org_id_val", _no_org)
    assert secret_use_actor_from_mcp() is None

    monkeypatch.setattr(mcp_server, "_ctx_org_id_val", lambda: _ORG_ID)

    def _no_user(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("no user")

    monkeypatch.setattr(mcp_server, "_ctx_user_id_val", _no_user)
    monkeypatch.setattr(mcp_server, "_ctx_role_val", lambda: "operator")
    monkeypatch.setattr(mcp_server, "_ctx_team_id_val", lambda: None)
    monkeypatch.setattr(mcp_server, "_ctx_key_grants", type("_G", (), {"get": staticmethod(lambda _default=None: None)})())
    actor = secret_use_actor_from_mcp()
    assert actor is not None
    assert actor.account_id is None
    assert actor.organisation_id == _ORG_ID


@pytest.mark.asyncio
async def test_default_profile_and_actor_without_org_and_profile_noop_branches(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    default_profile_id = uuid.uuid4()
    async with factory() as session:
        bindings = await graph_secret_bindings(
            session,
            org_id=_ORG_ID,
            nodes=[{"id": "n", "env_vars": {"K": "{{ secrets.KEY }}"}}],
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            default_profile_id=default_profile_id,
        )
    assert {b.target for b in bindings} == {"n:K"}

    actor_no_org = SecretUseActor(
        organisation_id=None,
        account_id=None,
        org_role="operator",
        key_grants=frozenset({"pipeline.graph.update"}),
        surface="rest",
        credential="api_key",
    )
    binding = _binding()
    async with factory() as session:
        with pytest.raises(SecretUseDenied) as exc:
            await enforce_secret_use(
                session,
                actor=actor_no_org,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                operation="op",
                resource_type="pipeline",
                resource_id=uuid.uuid4(),
                incoming={binding},
                stored={binding},
            )
        assert exc.value.reason == "binding_not_grandfathered"
    await secret_use._append_secret_use_denied(
        actor_no_org,
        surface=SURFACE_PIPELINE_NODE_ENV_VAR,
        operation="op",
        resource_type="pipeline",
        resource_id=None,
        reason="new_secret_binding",
        bindings=[binding],
        audit_context=None,
    )

    from types import SimpleNamespace

    profile_id = uuid.uuid4()
    profile = SimpleNamespace(
        id=profile_id,
        secret_refs_json=[],
        provider_type="e2b",
        image_ref="img:1",
        config_json={},
        network_policy="outbound",
        initialisation_strategy="git_clone",
    )
    unchanged = {
        "id": profile_id,
        "secret_refs_json": [],
        "provider_type": "e2b",
        "image_ref": "img:1",
        "config_json": {},
        "network_policy": "outbound",
        "initialisation_strategy": "git_clone",
    }
    non_holder = _actor(grants=frozenset({"environment_profile.update"}))
    async with factory() as session:
        assert not await enforce_environment_profile_secret_use(
            session,
            actor=non_holder,
            org_id=_ORG_ID,
            profile_id=profile_id,
            stored_profile=profile,
            incoming_profile=unchanged,
            operation="environment_profile.update",
        )
        changed = {**unchanged, "image_ref": "img:2"}
        assert not await enforce_environment_profile_secret_use(
            session,
            actor=non_holder,
            org_id=_ORG_ID,
            profile_id=profile_id,
            stored_profile=profile,
            incoming_profile=changed,
            operation="environment_profile.update",
        )


def test_key_minting_without_caller_grants_uses_live_role_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_live_role(*_args: Any, **_kwargs: Any) -> str:
        return "operator"

    monkeypatch.setattr("farna.api.routes.api_keys.resolve_role_from_membership", _fake_live_role)
    outcome = asyncio.run(
        enforce_grants_mint_cap_for(
            object(),  # type: ignore[arg-type]
            _ACCOUNT_ID,
            _ORG_ID,
            [SECRET_USE_PERMISSION],
            caller_grants=None,
        )
    )
    assert outcome is None


def test_grant_restricted_key_cannot_mint_role_bundle_key() -> None:
    from farna.api.mcp_tools.secrets_api_keys import _mint_api_key_txn
    from farna.api.routes.api_keys import _create_key_tx
    from farna.api.routes.service_accounts import (
        ServiceAccountKeyCreate,
        create_service_account_key_endpoint,
    )
    from farna.auth.jwt import TenantPrincipal
    from farna.core.mcp.scope_validator import MCPAuthorizationError

    principal = TenantPrincipal(
        username="restricted",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="operator",
        via_api_key=True,
        key_grants=frozenset({"api_key.create"}),
    )
    with pytest.raises(HTTPException) as rest_exc:
        asyncio.run(_create_key_tx(object(), principal, "CI", "operator", None, None, "org", None))  # type: ignore[arg-type]
    assert rest_exc.value.status_code == 403
    assert "grant-restricted" in str(rest_exc.value.detail)

    with pytest.raises(MCPAuthorizationError) as mcp_exc:
        asyncio.run(
            _mint_api_key_txn(
                org_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="CI",
                role="operator",
                team_uuid=None,
                parsed_expires_at=None,
                grants=None,
                caller_grants=frozenset({"api_key.create"}),
            )
        )
    assert "grant-restricted" in str(mcp_exc.value)

    self_principal = TenantPrincipal(
        username="service-key",
        organisation_id=_ORG_ID,
        account_id=_ACCOUNT_ID,
        org_role="operator",
        via_api_key=True,
        key_grants=frozenset({"api_key.create"}),
    )
    with pytest.raises(HTTPException) as svc_exc:
        asyncio.run(
            create_service_account_key_endpoint(
                service_account_id=_ACCOUNT_ID,
                req=ServiceAccountKeyCreate(name="CI", role="runner"),
                session=object(),  # type: ignore[arg-type]
                principal=self_principal,
            )
        )
    assert svc_exc.value.status_code == 403
    assert "grant-restricted" in str(svc_exc.value.detail)


@pytest.mark.asyncio
async def test_dependent_profile_scan_covers_agent_versions_and_composite_templates(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from farna.db.models.agent import Agent
    from farna.db.models.agent_version import AgentVersion, AgentVersionSecretRef
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.pipeline import Pipeline

    profile_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    parent_version_id = uuid.uuid4()
    child_version_id = uuid.uuid4()
    template_id = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="Versioned Agent",
                prompt_template="",
                kind="harness",
                slug="versioned-agent",
                required_environment_capabilities=[],
                connector_type_refs=[],
                retry_policy={},
                prompt_version_history=[],
            )
        )
        session.add(
            AgentVersion(
                id=parent_version_id,
                organisation_id=_ORG_ID,
                agent_id=agent_id,
                version_no=1,
                status="draft",
                kind="harness",
            )
        )
        session.add(
            AgentVersion(
                id=child_version_id,
                organisation_id=_ORG_ID,
                agent_id=agent_id,
                version_no=2,
                status="draft",
                kind="harness",
                parent_version_id=parent_version_id,
            )
        )
        session.add(
            AgentVersionSecretRef(
                organisation_id=_ORG_ID,
                agent_version_id=parent_version_id,
                env_var="PARENT_KEY",
                secret_key="secretref://PARENT_SECRET",
            )
        )
        session.add(
            AgentVersionSecretRef(
                organisation_id=_ORG_ID,
                agent_version_id=child_version_id,
                env_var="CHILD_KEY",
                secret_key="secretref://CHILD_SECRET",
            )
        )
        session.add(
            AgentVersionSecretRef(
                organisation_id=_ORG_ID,
                agent_version_id=child_version_id,
                env_var="REMOVED_KEY",
                mode="remove",
                secret_key=None,
            )
        )
        session.add(
            CompositeTemplate(
                id=template_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="profile-template",
                sub_pipeline_graph_json={"nodes": [{"id": "tnode", "env_vars": {"T": "{{ secrets.TEMPLATE_PROFILE_KEY }}"}}]},
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
        session.add(
            Pipeline(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="versioned-pipeline",
                visibility="org",
                environment_profile_id=profile_id,
                graph_nodes_json=[
                    {"id": "agent-version-node", "agent_version_id": str(child_version_id), "env_vars": {}},
                    {"id": "composite-node", "node_type": "composite", "composite_ref": str(template_id), "env_vars": {}},
                    {"id": "missing-version", "agent_version_id": str(uuid.uuid4()), "env_vars": {}},
                ],
                workspace_id=uuid.uuid4(),
            )
        )
    async with factory() as session:
        keys = await secret_use._dependent_graph_secret_keys(session, org_id=_ORG_ID, profile_id=profile_id)
    assert keys == {"PARENT_SECRET", "CHILD_SECRET", "TEMPLATE_PROFILE_KEY"}


@pytest.mark.asyncio
async def test_library_primitive_binding_helper_branches(factory: async_sessionmaker[AsyncSession]) -> None:
    assert not secret_use._iter_content_node_lists("not-a-mapping")
    content = {
        "nodes": [{"id": "n", "env_vars": {"A": "{{ secrets.KEY_A }}"}}],
        "graph_nodes": ["not-a-node", {"id": "g", "env_vars": "bad"}, {"id": "g2", "env_vars": {"B": "{{ secrets.KEY_B }}"}}],
        "graph_nodes_json": [{"id": "j", "env_vars": {"PLAIN": "value", "C": "{{ secrets.KEY_C }}"}}],
        "pipeline": {"graph_nodes_json": [{"id": "p", "env_vars": {"D": "{{ secrets.KEY_D }}"}}]},
        "bundle": {"pipeline": {"graph_nodes_json": [{"id": "b", "env_vars": {"E": "{{ secrets.KEY_E }}"}}]}},
    }
    assert not secret_use._iter_content_node_lists({"bundle": {"pipeline": {"graph_nodes_json": "bad"}}})
    bindings = secret_use.library_primitive_secret_bindings(content)
    assert {b.target for b in bindings} == {
        "nodes:n:A",
        "graph_nodes:g2:B",
        "graph_nodes_json:j:C",
        "pipeline.graph_nodes_json:p:D",
        "bundle.pipeline.graph_nodes_json:b:E",
    }
    await secret_use.record_library_primitive_stamps(AsyncMock(), org_id=_ORG_ID, resource_id=None, content=content)
    async with factory() as session:
        holder = _actor(grants=None)
        assert (
            await enforce_secret_use(
                session,
                actor=holder,
                surface="library_primitive_content",
                operation="test",
                resource_type="library_primitive",
                resource_id=None,
                incoming=bindings,
                stored=set(),
                is_new_resource=True,
            )
            is None
        )
        await secret_use.record_library_primitive_stamps(
            session,
            org_id=_ORG_ID,
            resource_id=uuid.uuid4(),
            content={"nodes": []},
        )
        await secret_use.enforce_library_primitive_secret_use(
            session,
            actor=holder,
            org_id=_ORG_ID,
            resource_id=uuid.uuid4(),
            incoming_content=content,
            stored_content=content,
            operation="library.update_primitive",
        )


@pytest.mark.asyncio
async def test_agent_row_enforcement_branches(factory: async_sessionmaker[AsyncSession]) -> None:
    from farna.db.models.pipeline import Pipeline

    async with factory() as session:
        await secret_use.enforce_agent_row_secret_use(
            session,
            actor=None,
            org_id=_ORG_ID,
            agent_id=uuid.uuid4(),
            updates={"name": "unchanged-delivery"},
        )
    agent_id = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            Pipeline(
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="malformed-agent-pipeline",
                graph_nodes_json="not-a-list",
                workspace_id=uuid.uuid4(),
            )
        )
        session.add(
            Pipeline(
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="unmatched-agent-pipeline",
                graph_nodes_json=["not-a-node", {"id": "n", "agent_id": str(uuid.uuid4()), "env_vars": {}}],
                workspace_id=uuid.uuid4(),
            )
        )
        session.add(
            Pipeline(
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="matched-agent-pipeline",
                graph_nodes_json=[
                    "not-a-node",
                    {"id": "n", "agent_id": str(agent_id), "env_vars": {}},
                    {"id": "other", "agent_id": str(uuid.uuid4()), "env_vars": {}},
                ],
                workspace_id=uuid.uuid4(),
            )
        )
    async with factory() as session:
        outcome = await secret_use.enforce_agent_row_secret_use(
            session,
            actor=_actor(grants=None),
            org_id=_ORG_ID,
            agent_id=agent_id,
            updates={"agent_commands": ["echo hi"], "schema_profile": "verbatim"},
        )
    assert outcome is None


@pytest.mark.asyncio
async def test_agent_version_child_inherits_parent_grandfather_stamp(factory: async_sessionmaker[AsyncSession]) -> None:
    from farna.db.models.agent import Agent
    from farna.db.models.agent_version import AgentVersion

    agent_id = uuid.uuid4()
    parent_id = uuid.uuid4()
    child_id = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="Version Agent",
                description="Version agent description",
                prompt_template="prompt",
                kind="harness",
                required_environment_capabilities=[],
                connector_type_refs=[],
                retry_policy={},
                prompt_version_history=[],
            )
        )
        session.add(
            AgentVersion(
                id=parent_id,
                organisation_id=_ORG_ID,
                agent_id=agent_id,
                version_no=1,
                status="draft",
                kind="harness",
            )
        )
        session.add(
            AgentVersion(
                id=child_id,
                organisation_id=_ORG_ID,
                agent_id=agent_id,
                version_no=2,
                status="draft",
                kind="harness",
                parent_version_id=parent_id,
            )
        )
        session.add(
            SecretRefGrandfather(
                organisation_id=_ORG_ID,
                surface=secret_use.SURFACE_AGENT_VERSION_SECRET_REF,
                resource_id=parent_id,
                target="OPENAI_API_KEY",
                secret_key="AGENT_KEY",
            )
        )
    non_holder = _actor(grants=frozenset({"agent.update"}))
    binding = SecretBinding(
        surface=secret_use.SURFACE_AGENT_VERSION_SECRET_REF,
        target="OPENAI_API_KEY",
        secret_key="AGENT_KEY",
        node_id=None,
        delivery_digest="d",
    )
    async with factory() as session, session.begin():
        await enforce_secret_use(
            session,
            actor=non_holder,
            surface=secret_use.SURFACE_AGENT_VERSION_SECRET_REF,
            operation="agent_version.update",
            resource_type="agent_version",
            resource_id=child_id,
            incoming={binding},
            stored={binding},
        )
        ancestor_stamps = await secret_use._load_agent_version_ancestor_stamps(
            session,
            org_id=_ORG_ID,
            version_id=child_id,
        )
        assert ancestor_stamps == {("OPENAI_API_KEY", "AGENT_KEY")}
        assert not await secret_use._load_agent_version_ancestor_stamps(
            session,
            org_id=_ORG_ID,
            version_id=uuid.uuid4(),
        )
    with pytest.raises(SecretUseDenied):
        async with factory() as session, session.begin():
            await enforce_secret_use(
                session,
                actor=non_holder,
                surface=secret_use.SURFACE_AGENT_VERSION_SECRET_REF,
                operation="agent_version.update",
                resource_type="agent_version",
                resource_id=child_id,
                incoming={SecretBinding(surface=secret_use.SURFACE_AGENT_VERSION_SECRET_REF, target="OPENAI_API_KEY", secret_key="OTHER_KEY", node_id=None, delivery_digest="d")},
                stored={binding},
            )


@pytest.mark.asyncio
async def test_agent_row_every_delivery_field_change_requires_secret_use(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from farna.db.models.agent import Agent
    from farna.db.models.pipeline import Pipeline as PipelineRow

    agent_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node = {
        "id": "node-1",
        "node_type": "sandbox_agent",
        "agent_id": str(agent_id),
        "env_vars": {"API_KEY": "{{ secrets.API_KEY }}"},
    }
    async with factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="All Fields Agent",
                description="All fields agent description",
                prompt_template="old prompt",
                agent_commands=["echo old"],
                model_backend_id=uuid.uuid4(),
                parameter_schema_id=uuid.uuid4(),
                token_budget=100,
                template_id=uuid.uuid4(),
                connector_type_refs=[{"type": "github"}],
                required_environment_capabilities=["docker"],
                schema_profile="verbatim",
                kind="inline_llm",
                retry_policy={},
                prompt_version_history=[],
            )
        )
        session.add(
            PipelineRow(
                id=pipeline_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="all-fields-pipeline",
                graph_nodes_json=[node],
                visibility="org",
            )
        )
        session.add(
            SecretRefGrandfather(
                organisation_id=_ORG_ID,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                resource_id=pipeline_id,
                target="node-1:API_KEY",
                secret_key="API_KEY",
            )
        )
    non_holder = _actor(grants=frozenset({"agent.update"}))
    changed_updates: list[dict[str, Any]] = [
        {"agent_commands": ["echo new"]},
        {"prompt_template": "new prompt"},
        {"model_backend_id": str(uuid.uuid4())},
        {"parameter_schema_id": str(uuid.uuid4())},
        {"token_budget": None},
        {"template_id": str(uuid.uuid4())},
        {"connector_type_refs": [{"type": "slack"}]},
        {"required_environment_capabilities": ["docker", "e2b"]},
        {"schema_profile": "runtime-sdk"},
    ]
    for updates in changed_updates:
        with pytest.raises(SecretUseDenied):
            async with factory() as session, session.begin():
                await secret_use.enforce_agent_row_secret_use(
                    session,
                    actor=non_holder,
                    org_id=_ORG_ID,
                    agent_id=agent_id,
                    updates=updates,
                )
    async with factory() as session, session.begin():
        outcome = await secret_use.enforce_agent_row_secret_use(
            session,
            actor=non_holder,
            org_id=_ORG_ID,
            agent_id=agent_id,
            updates={"token_budget": 100},
        )
    assert outcome is None


@pytest.mark.asyncio
async def test_agent_version_ancestor_stamp_reader_fails_closed_on_error() -> None:
    failing_session = AsyncMock()
    failing_session.execute = AsyncMock(side_effect=RuntimeError("db down"))
    stamps = await secret_use._load_agent_version_ancestor_stamps(
        failing_session,
        org_id=_ORG_ID,
        version_id=uuid.uuid4(),
    )
    assert not stamps


@pytest.mark.asyncio
async def test_agent_row_enforcement_handles_malformed_and_unmatched_composite_templates(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from farna.db.models.composite_template import CompositeTemplate

    agent_id = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="malformed-template",
                sub_pipeline_graph_json="not-a-mapping",
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="bad-nodes-template",
                sub_pipeline_graph_json={"nodes": "not-a-list"},
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="unmatched-template",
                sub_pipeline_graph_json={"nodes": [{"id": "n", "agent_id": str(uuid.uuid4()), "env_vars": {}}]},
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
    async with factory() as session, session.begin():
        outcome = await secret_use.enforce_agent_row_secret_use(
            session,
            actor=_actor(grants=frozenset({"agent.update"})),
            org_id=_ORG_ID,
            agent_id=agent_id,
            updates={"agent_commands": ["echo changed"]},
        )
    assert outcome is None


@pytest.mark.asyncio
async def test_dependent_graph_secret_keys_resolves_agent_id_current_version_on_pipeline_and_template(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from farna.db.models.agent import Agent
    from farna.db.models.agent_version import AgentVersion, AgentVersionSecretRef
    from farna.db.models.composite_template import CompositeTemplate
    from farna.db.models.pipeline import Pipeline

    profile_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    version_id = uuid.uuid4()
    async with factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="Version Bound Agent",
                description="Version bound description",
                prompt_template="prompt",
                kind="harness",
                required_environment_capabilities=[],
                connector_type_refs=[],
                retry_policy={},
                prompt_version_history=[],
            )
        )
        await session.flush()
        session.add(
            AgentVersion(
                id=version_id,
                organisation_id=_ORG_ID,
                agent_id=agent_id,
                version_no=1,
                status="draft",
                kind="harness",
            )
        )
        await session.flush()
        agent_row = await session.get(Agent, agent_id)
        assert agent_row is not None
        agent_row.current_version_id = version_id
        session.add(
            AgentVersionSecretRef(
                organisation_id=_ORG_ID,
                agent_version_id=version_id,
                env_var="OPENAI_API_KEY",
                secret_key="secretref://AGENT_KEY",
            )
        )
        session.add(
            Pipeline(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="agent-bound-pipeline",
                graph_nodes_json=[
                    {
                        "id": "pipeline-node",
                        "agent_id": str(agent_id),
                        "environment_profile_id": str(profile_id),
                        "env_vars": {},
                    },
                    {
                        "id": "other-profile-node",
                        "agent_id": str(agent_id),
                        "environment_profile_id": str(uuid.uuid4()),
                        "env_vars": {},
                    },
                ],
                environment_profile_id=profile_id,
                visibility="org",
                workspace_id=uuid.uuid4(),
            )
        )
        session.add(
            CompositeTemplate(
                id=uuid.uuid4(),
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="agent-bound-template",
                sub_pipeline_graph_json={
                    "nodes": [
                        {
                            "id": "template-node",
                            "agent_id": str(agent_id),
                            "environment_profile_id": str(profile_id),
                            "env_vars": {},
                        }
                    ]
                },
                parameter_ports_json=[],
                version="1.0.0",
            )
        )
    async with factory() as session:
        keys = await secret_use._dependent_graph_secret_keys(session, org_id=_ORG_ID, profile_id=profile_id)
    assert keys == {"AGENT_KEY"}


@pytest.mark.asyncio
async def test_collection_upgrade_reconcile_denies_agent_change_for_restricted_actor(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from farna.core.library_service.upgrade import _reconcile_agent_entity
    from farna.db.models.agent import Agent
    from farna.db.models.pipeline import Pipeline

    agent_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node = {
        "id": "node-1",
        "node_type": "sandbox_agent",
        "agent_id": str(agent_id),
        "env_vars": {"API_KEY": "{{ secrets.API_KEY }}"},
    }
    async with factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="Upgrade Agent",
                description="Upgrade agent description",
                prompt_template="old prompt",
                prompt_version_history=[],
                agent_commands=["echo old"],
                kind="inline_llm",
                required_environment_capabilities=[],
                connector_type_refs=[],
                retry_policy={},
            )
        )
        session.add(
            Pipeline(
                id=pipeline_id,
                organisation_id=_ORG_ID,
                account_id=_ACCOUNT_ID,
                name="upgrade-bound-pipeline",
                graph_nodes_json=[node],
                visibility="org",
                workspace_id=uuid.uuid4(),
            )
        )
        session.add(
            SecretRefGrandfather(
                organisation_id=_ORG_ID,
                surface=SURFACE_PIPELINE_NODE_ENV_VAR,
                resource_id=pipeline_id,
                target="node-1:API_KEY",
                secret_key="API_KEY",
            )
        )
    restricted = _actor(grants=frozenset({"library.manage"}))
    warnings: list[str] = []
    with pytest.raises(SecretUseDenied):
        async with factory() as session, session.begin():
            await _reconcile_agent_entity(
                session,
                _ORG_ID,
                agent_id,
                {"prompt_template": "new prompt"},
                {},
                warnings,
                secret_use_actor=restricted,
            )
    async with factory() as session:
        stored = await session.get(Agent, agent_id)
        assert stored is not None
        assert stored.prompt_template == "old prompt"
    holder = _actor(role="operator", grants=None)
    async with factory() as session, session.begin():
        ok = await _reconcile_agent_entity(
            session,
            _ORG_ID,
            agent_id,
            {"prompt_template": "new prompt"},
            {},
            warnings,
            secret_use_actor=holder,
        )
    assert ok is True
    async with factory() as session:
        stored = await session.get(Agent, agent_id)
        assert stored is not None
        assert stored.prompt_template == "new prompt"


async def test_enforce_graph_secret_use_rejects_unknown_option() -> None:
    with pytest.raises(TypeError, match="unexpected enforce_graph_secret_use options"):
        await enforce_graph_secret_use(
            None,  # type: ignore[arg-type]
            actor=None,
            org_id=_ORG_ID,
            surface=SURFACE_PIPELINE_NODE_ENV_VAR,
            resource_id=None,
            incoming_nodes=[],
            stored_nodes=[],
            operation="pipeline.graph.update",
            resource_type="pipeline",
            unknown_option=True,  # type: ignore[call-arg]
        )
