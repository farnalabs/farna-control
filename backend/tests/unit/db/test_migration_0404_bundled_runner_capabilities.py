"""Migration 0404 backfills Bundled Runner capability tokens on upgraded installs."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import make_url

from farna.migration_gate import classify_file, classify_stop

_MIGRATION_PATH = Path(__file__).parents[3] / "src" / "farna" / "db" / "migrations" / "versions" / "0404_bundled_runner_capabilities.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0404_bundled_runner_capabilities", _MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sync_url(raw: str) -> str:
    return re.sub(r"^postgresql(\+[a-z0-9]+)?://", "postgresql+psycopg://", raw, flags=re.IGNORECASE)


def _docker_daemon_socket_present() -> bool:
    if os.environ.get("DOCKER_HOST"):
        return True
    candidates = [Path("/var/run/docker.sock"), Path("~/.docker/run/docker.sock").expanduser()]
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime:
        candidates.append(Path(xdg_runtime) / "docker.sock")
    return any(path.exists() for path in candidates)


@pytest.fixture(scope="module")
def pg_url() -> Iterator[str]:
    if not _docker_daemon_socket_present():
        pytest.skip("testcontainers Postgres unavailable (no Docker daemon socket reachable)")
    container = None
    try:
        from testcontainers.community.postgres import PostgresContainer

        container = PostgresContainer("postgres:16-alpine")
        container.start()
    except Exception as exc:
        if container is not None:
            with contextlib.suppress(Exception):
                container.stop()
        pytest.skip(f"testcontainers Postgres unavailable: {exc}")
    try:
        yield _sync_url(container.get_connection_url())
    finally:
        container.stop()


@pytest.fixture
def engine(pg_url: str) -> Iterator[sa.Engine]:
    base_url = make_url(pg_url)
    admin = sa.create_engine(base_url, isolation_level="AUTOCOMMIT")
    database = f"m0404_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{database}"')
    test_engine = sa.create_engine(base_url.set(database=database))
    try:
        yield test_engine
    finally:
        test_engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        admin.dispose()


_DDL = """
CREATE TABLE public.environment_profiles (
    id uuid PRIMARY KEY,
    organisation_id uuid NOT NULL,
    name varchar(255) NOT NULL,
    provider_type varchar(50) NOT NULL,
    capabilities_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    deleted_at timestamp with time zone
)
"""


def _capture_upgrade_sql(monkeypatch: pytest.MonkeyPatch) -> str:
    module = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)
    module.upgrade()
    assert len(executed) == 1
    return executed[0]


def test_revision_continues_the_current_head_and_passes_the_gate() -> None:
    module = _load_migration()
    assert module.revision == "0404_bundled_runner_capabilities"
    assert module.down_revision == "0395_secret_use_grandfather"
    assert not classify_file(_MIGRATION_PATH)
    assert classify_stop(_MIGRATION_PATH) is None


def test_downgrade_is_an_intentional_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    executed: list[str] = []
    monkeypatch.setattr(op, "execute", executed.append)
    module.downgrade()
    assert not executed


def test_backfill_preserves_operator_tokens_and_dedupes_on_existing_rows(engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    statement = _capture_upgrade_sql(monkeypatch)
    org_id = uuid.uuid4()
    rows = {
        "seeded-empty": (uuid.uuid4(), org_id, "Bundled Runner (Docker)", "runner_docker", "[]", None),
        "seeded-operator": (uuid.uuid4(), org_id, "Bundled Runner (Docker)", "runner_docker", '["gpu", "harness:opencodev1", "docker"]', None),
        "renamed-seeded": (uuid.uuid4(), org_id, "Renamed Runner", "runner_docker", '["docker"]', None),
        "other-provider": (uuid.uuid4(), org_id, "Bundled Runner (Docker)", "e2b", "[]", None),
        "soft-deleted": (uuid.uuid4(), org_id, "Bundled Runner (Docker)", "runner_docker", "[]", "2026-01-01T00:00:00+00:00"),
        "json-null": (uuid.uuid4(), org_id, "Bundled Runner (Docker)", "runner_docker", "null", None),
        "kubernetes-seeded": (uuid.uuid4(), org_id, "Kubernetes Runner", "kubernetes", "[]", None),
        "kubernetes-operator": (uuid.uuid4(), org_id, "Kubernetes Runner", "kubernetes", '["gpu", "bootstrapper:farna-bootstrapper"]', None),
        "kubernetes-custom": (uuid.uuid4(), org_id, "Team Kubernetes", "kubernetes", "[]", None),
    }
    with engine.begin() as conn:
        conn.execute(sa.text(_DDL))
        for row_id, row_org, name, provider, capabilities, deleted_at in rows.values():
            conn.execute(
                sa.text("INSERT INTO public.environment_profiles (id, organisation_id, name, provider_type, capabilities_json, deleted_at) VALUES (:id, :org, :name, :provider, CAST(:caps AS jsonb), CAST(:deleted AS timestamptz))"),
                {"id": row_id, "org": row_org, "name": name, "provider": provider, "caps": capabilities, "deleted": deleted_at},
            )
        conn.execute(sa.text(statement))
        after_first = {label: conn.execute(sa.text("SELECT capabilities_json FROM public.environment_profiles WHERE id = :id"), {"id": row[0]}).scalar_one() for label, row in rows.items()}
        conn.execute(sa.text(statement))
        after_second = {label: conn.execute(sa.text("SELECT capabilities_json FROM public.environment_profiles WHERE id = :id"), {"id": row[0]}).scalar_one() for label, row in rows.items()}
    assert after_second == after_first
    assert after_first["seeded-empty"] == ["harness:opencodev1", "bootstrapper:farna-bootstrapper"]
    assert after_first["seeded-operator"] == ["gpu", "harness:opencodev1", "docker", "bootstrapper:farna-bootstrapper"]
    assert after_first["renamed-seeded"] == ["docker", "harness:opencodev1", "bootstrapper:farna-bootstrapper"]
    assert not after_first["other-provider"]
    assert not after_first["soft-deleted"]
    assert after_first["json-null"] == ["harness:opencodev1", "bootstrapper:farna-bootstrapper"]
    assert after_first["kubernetes-seeded"] == ["harness:opencodev1", "bootstrapper:farna-bootstrapper"]
    assert after_first["kubernetes-operator"] == ["gpu", "bootstrapper:farna-bootstrapper", "harness:opencodev1"]
    assert not after_first["kubernetes-custom"]
