"""FAR-2935 — the install route writes the accepted baseline (real DB).

The companion `test_library_collection.py` test asserts the route contract with
a mocked service. This test goes one step further: it drives the real
``install_collection`` service through the HTTP route against a real SQLite
database (only the pin/materialisation edges are faked), so "accept true writes
a baseline naming the operator" and "false/omitted writes none and the gate
fails closed" are proved end to end at the API boundary.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session

import farna.db.models  # noqa: F401
from farna.api.dependencies import _get_engine, get_db_session, get_plan_context
from farna.api.main import app
from farna.auth.dependencies import get_current_tenant_user, get_current_user
from farna.auth.jwt import AuthenticatedPrincipal
from farna.core.feature_flags import FeatureFlagRegistry
from farna.core.library_service import _seed_data
from farna.core.library_service import install as install_mod
from farna.core.library_service.runnability import Readiness
from farna.core.licence_gate import content
from farna.core.licence_gate.baseline import run_gate
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.licence_gate import LicenceGateBaseline, LicenceGateVerdict, LicenceGateWaiver
from farna.db.models.organisation import Organisation
from farna.settings import Settings

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f2")
_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_MANIFESTS = {"requirements.txt": "package==1.0.0\n"}
_INVENTORY = {"package": "AGPL-3.0"}
_VALID_32 = "a" * 32

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    CollectionInstall.__table__,
    LicenceGateBaseline.__table__,
    LicenceGateWaiver.__table__,
    LicenceGateVerdict.__table__,
]


def _seed_database(db_path: Any) -> None:
    sync_engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(sync_engine, tables=_TABLES)
    with Session(sync_engine) as session, session.begin():
        session.add(Organisation(id=_ORG_ID, name="Org A", slug="org-a"))
        session.add(
            Account(
                id=_USER_ID,
                email="operator@example.com",
                display_name="The Operator",
                kind="human",
                auth_provider="local",
                active=True,
            )
        )
    sync_engine.dispose()


def _settings() -> Settings:
    return Settings(database_url="postgresql+asyncpg://localhost/test", secret_key=_VALID_32, fernet_key=_VALID_32, admin_password="testpass")


def _principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        username="testuser",
        organisation_id=_ORG_ID,
        account_id=_USER_ID,
        org_role="admin",
        is_system_admin=False,
        team_id=None,
    )


def _build_client(db_path: Any) -> TestClient:
    principal = _principal()

    async def override_session() -> AsyncGenerator[AsyncSession, None]:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                yield session
        finally:
            await engine.dispose()

    app.dependency_overrides[get_db_session] = override_session
    app.dependency_overrides[_get_engine] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_tenant_user] = lambda: principal
    app.dependency_overrides[get_plan_context] = lambda: MagicMock(feature_enabled=lambda *_a, **_k: True)
    registry = FeatureFlagRegistry(current_tier="community")
    registry.set_override("library_collection", True)
    with patch("farna.api.routes.library.get_registry", return_value=registry):
        return TestClient(app)


def _gate_collection() -> Any:
    return install_mod._clone_builtin(_seed_data._BUILTIN_BY_SLUG[("library_collection", content.COLLECTION_SLUG)])


def _gate_pins() -> list[Any]:
    return [
        _seed_data._BUILTIN_BY_SLUG[("agent", content.AGENT_SLUG)],
        _seed_data._BUILTIN_BY_SLUG[("pipeline_template", content.PIPELINE_SLUG)],
    ]


def _install(client: TestClient, collection: Any, payload: dict[str, Any] | None) -> Any:
    # The real service resolves pins/persists/materialises inside the route
    # transaction; only those edges are faked.
    with (
        patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
        patch.object(install_mod, "_resolve_pin", new=AsyncMock(side_effect=_resolve_pin)),
        patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=collection.id)),
        patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=None)),
        patch.object(install_mod, "materialise_connector_bindings", new=AsyncMock()),
        patch.object(
            install_mod,
            "materialize_import",
            new=AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": None}),
        ),
        patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        patch.object(install_mod, "_record_entities", new=MagicMock()),
        patch("farna.api.routes.library._load_installed_entities", new=AsyncMock(return_value=[])),
        patch(
            "farna.api.routes.library._load_install_facts",
            new=AsyncMock(return_value=SimpleNamespace(runnable=True, readiness=Readiness(runnable=True, unmet=[]), update_available=False, available_version=None)),
        ),
    ):
        if payload is None:
            return client.post(f"/api/v1/libraries/collections/{collection.id}/install")
        return client.post(f"/api/v1/libraries/collections/{collection.id}/install", json=payload)


def _resolve_pin(_session: Any, _org: Any, slug: str, _version: str) -> Any:
    return {pin.slug: pin for pin in _gate_pins()}[slug]


def _baseline_rows(db_path: Any) -> list[LicenceGateBaseline]:
    sync_engine = create_engine(f"sqlite:///{db_path}")
    try:
        with Session(sync_engine) as session:
            return list(session.execute(select(LicenceGateBaseline)).scalars().all())
    finally:
        sync_engine.dispose()


def _waiver_count(db_path: Any) -> int:
    sync_engine = create_engine(f"sqlite:///{db_path}")
    try:
        with Session(sync_engine) as session:
            return int(session.execute(select(func.count()).select_from(LicenceGateWaiver)).scalar_one())
    finally:
        sync_engine.dispose()


def _run_gate_on(db_path: Any, install_id: uuid.UUID) -> Any:
    async def runner() -> Any:
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
                return await run_gate(
                    session,
                    org_id=_ORG_ID,
                    install_id=install_id,
                    manifests={"requirements.txt": "package==1.0.0\n"},
                    licence_inventory=_INVENTORY,
                    now=_NOW,
                )
        finally:
            await engine.dispose()

    return asyncio.run(runner())


class TestRouteWritesBaseline:
    def test_accept_true_writes_a_baseline_naming_the_authenticated_operator(self, tmp_path: Any) -> None:
        db_path = tmp_path / "route.db"
        _seed_database(db_path)
        client = _build_client(db_path)
        collection = _gate_collection()

        resp = _install(
            client,
            collection,
            {
                "accept_licence_gate_baseline": True,
                "licence_gate_manifests": _MANIFESTS,
                "licence_gate_licence_inventory": _INVENTORY,
                "licence_gate_baseline_reason": "reviewed at install",
            },
        )

        assert resp.status_code == 201, resp.text
        install_id = uuid.UUID(resp.json()["install_id"])
        baselines = _baseline_rows(db_path)
        assert len(baselines) == 1
        assert baselines[0].collection_install_id == install_id
        assert baselines[0].accepted_by_account_id == _USER_ID
        assert baselines[0].accepted_by_identity == "operator@example.com"
        assert baselines[0].reason == "reviewed at install"
        assert _waiver_count(db_path) == 1

    def test_false_acceptance_writes_no_baseline_and_the_install_gate_fails_closed(self, tmp_path: Any) -> None:
        db_path = tmp_path / "route-declined.db"
        _seed_database(db_path)
        client = _build_client(db_path)

        resp = _install(
            client,
            _gate_collection(),
            {"accept_licence_gate_baseline": False, "licence_gate_manifests": _MANIFESTS},
        )

        assert resp.status_code == 201, resp.text
        install_id = uuid.UUID(resp.json()["install_id"])
        assert not _baseline_rows(db_path)
        verdict = _run_gate_on(db_path, install_id)
        assert verdict.verdict == "fail"
        assert [finding.package_name for finding in verdict.blocking] == ["package"]

    def test_omitted_acceptance_writes_no_baseline_and_the_install_gate_fails_closed(self, tmp_path: Any) -> None:
        db_path = tmp_path / "route-omitted.db"
        _seed_database(db_path)
        client = _build_client(db_path)

        resp = _install(client, _gate_collection(), None)

        assert resp.status_code == 201, resp.text
        install_id = uuid.UUID(resp.json()["install_id"])
        assert not _baseline_rows(db_path)
        verdict = _run_gate_on(db_path, install_id)
        assert verdict.verdict == "fail"
