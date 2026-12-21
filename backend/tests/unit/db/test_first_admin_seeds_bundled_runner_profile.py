"""FAR-2981: the documented first-admin path must seed the Bundled Runner profile.

A fresh 0.3.333 install created the Default Organisation through
``farna-control users add ... --admin`` but left the install with no runner
profile, so an agent node could not execute until an operator seeded
``seed_bundled_runner_profile`` by hand.

The gap was in the shared account seeder: the org-creation hook
(``db.crud.organisation.create_organisation``) seeds the profile, but the
first-admin route creates its org through ``ensure_default_organisation`` (which
has no owner account yet) and then creates the account through
``db.seed.seed_modulo_user`` — a path that never seeded. ``api.main``'s boot
seed only lands a profile when an account already exists at boot, which is not
the case on a fresh install whose only account is created afterwards by the CLI.

These tests run the REAL documented first-admin path (``farna.cli.users._add_user``
— the function the ``users add`` command calls) against a hermetic file-backed
SQLite database, exactly as the existing CLI tests do. No fixture fabricates the
profile; the assertion reads the ``environment_profiles`` table the path wrote.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import farna.cli.users as users_module
import farna.launcher.entry as launcher_entry_module
from farna.db.bundled_runner_template import (
    BUNDLED_RUNNER_IMAGE_REF,
    BUNDLED_RUNNER_PROVIDER_TYPE,
    TEMPLATE_PROFILE_NAME,
    is_placeholder_bundled_runner_image_ref,
)
from farna.db.models.base import Base
from farna.db.models.environment_profile import EnvironmentProfile

PASSWORD = "Sup3r-Secret!Pass"

#: A synthetic release-baked image reference, the shape the release workflow
#: injects into ``BUNDLED_RUNNER_IMAGE_REF`` before the image is built. Used to
#: prove the seeded row carries the RELEASE constant rather than a hard-coded
#: all-zero placeholder.
_RELEASE_IMAGE_REF = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:402c6bfd" + "a" * 56

T = TypeVar("T")


def run_db[T](factory: Callable[[], Awaitable[T]]) -> T:
    """Run one DB coroutine on a private event loop (the existing CLI test style)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(factory())
    finally:
        loop.close()


def _needed_tables() -> list[Any]:
    """The tables the first-admin path touches, in FK order.

    Scoped like the sibling hermetic suites: broader metadata carries
    Postgres-only column types SQLite cannot render.
    """
    wanted = {"accounts", "organisations", "org_memberships", "environment_profiles", "teams"}
    return [table for table in Base.metadata.sorted_tables if table.name in wanted]


def _create_schema(db_url: str) -> None:
    async def go() -> None:
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_needed_tables()))
                # The path inserts a membership and an owned profile; SQLite FK
                # ordering must not turn an otherwise-valid seed into an error.
                await conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        finally:
            await engine.dispose()

    run_db(go)


def _add_first_admin(db_url: str, email: str = "first@example.com") -> str:
    """Drive the REAL first-admin path, not a hand-built org/account fixture."""
    return run_db(lambda: users_module._add_user(db_url, email, PASSWORD, True))


def _profiles(db_url: str) -> list[tuple[str, str, str | None, str]]:
    """Read the seeded profile rows: (name, provider_type, image_ref, org_id)."""
    from farna.db.soft_delete import register_soft_delete_filter

    # The soft-delete filter is an import side effect of farna.db.session; assert
    # it in this process rather than relying on another module having imported it.
    register_soft_delete_filter()

    async def go() -> list[tuple[str, str, str | None, str]]:
        engine = create_async_engine(db_url)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                rows = (await session.execute(select(EnvironmentProfile).order_by(EnvironmentProfile.name))).scalars().all()
                return [(row.name, row.provider_type, row.image_ref, str(row.organisation_id)) for row in rows]
        finally:
            await engine.dispose()

    return run_db(go)


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'first-admin.db'}"


@pytest.fixture(autouse=True)
def _configured_docker_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://127.0.0.1:2375")
    monkeypatch.delenv("FARNA_CONTROL_KUBERNETES_ENABLED", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_E2B_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def isolated_launcher_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the CLI away from any real launcher data dir (mirrors the CLI suite)."""
    root = tmp_path / "launcher-root"
    root.mkdir()
    monkeypatch.setattr(launcher_entry_module, "default_data_dir", lambda: root)
    return root


@pytest.fixture(autouse=True)
def audit_append_spy(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The hermetic schema has no ``audit_events`` table; spy the append (FAR-1561)."""
    spy = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr("farna.core.audit_logger.append_audit_event", spy)
    return spy


def test_first_admin_seeds_the_bundled_runner_profile(db_url: str) -> None:
    """REGRESSION: without the account-seeder hook this table is empty (FAR-2981)."""
    _create_schema(db_url)

    output = _add_first_admin(db_url)

    org_id = _only_org_id(db_url)
    assert "in organisation 'Default Organisation'" in output
    profiles = _profiles(db_url)
    assert len(profiles) == 1
    name, provider_type, image_ref, profile_org_id = profiles[0]
    assert name == TEMPLATE_PROFILE_NAME
    assert provider_type == BUNDLED_RUNNER_PROVIDER_TYPE
    assert BUNDLED_RUNNER_PROVIDER_TYPE == "runner_docker"
    assert image_ref == BUNDLED_RUNNER_IMAGE_REF
    assert profile_org_id == org_id


def test_first_admin_seeds_the_release_image_ref_not_a_baked_placeholder(
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row must carry whatever release pinned into the constant, not the placeholder."""
    monkeypatch.setattr(
        "farna.db.bundled_runner_template.BUNDLED_RUNNER_IMAGE_REF",
        _RELEASE_IMAGE_REF,
    )
    _create_schema(db_url)

    _add_first_admin(db_url)

    profiles = _profiles(db_url)
    assert len(profiles) == 1
    image_ref = profiles[0][2]
    assert image_ref == _RELEASE_IMAGE_REF
    assert not is_placeholder_bundled_runner_image_ref(image_ref)


def test_a_second_admin_does_not_duplicate_the_profile(db_url: str) -> None:
    """The seed is idempotent; two users in one org keep one profile row."""
    _create_schema(db_url)

    _add_first_admin(db_url, "one@example.com")
    _add_first_admin(db_url, "two@example.com")

    assert len(_profiles(db_url)) == 1


def _system_admin_flag(db_url: str, email: str) -> bool:
    from farna.db.models.account import Account

    async def go() -> bool:
        engine = create_async_engine(db_url)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                account = (await session.execute(select(Account).where(Account.email == email))).scalars().one()
                return bool(account.is_system_admin)
        finally:
            await engine.dispose()

    return run_db(go)


def test_first_human_is_system_admin_and_the_second_is_not(db_url: str) -> None:
    """FAR-348: the FIRST human on the install is the system admin; the next is
    never auto-promoted, driven through the real ``users add`` path."""
    _create_schema(db_url)

    _add_first_admin(db_url, "one@example.com")
    _add_first_admin(db_url, "two@example.com")

    assert _system_admin_flag(db_url, "one@example.com") is True
    assert _system_admin_flag(db_url, "two@example.com") is False


def _only_org_id(db_url: str) -> str:
    from farna.db.models.organisation import Organisation

    async def go() -> str:
        engine = create_async_engine(db_url)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                org = (await session.execute(select(Organisation))).scalars().one()
                return str(org.id)
        finally:
            await engine.dispose()

    return run_db(go)


def test_boot_user_seed_also_lands_the_profile() -> None:
    """The FARNA_CONTROL_USERS boot path shares ``seed_modulo_user``; prove it seeds too.

    Calls the real bulk seeder (as the API boot does) with a factory over a
    hermetic SQLite database; the tenant org and the first account are both
    created by the seeder itself, exactly the fresh-install sequence.
    """
    import tempfile

    from farna.db.seed import seed_modulo_users

    directory = tempfile.mkdtemp(prefix="far2981-")
    db_url = f"sqlite+aiosqlite:///{Path(directory) / 'boot.db'}"
    _create_schema(db_url)

    async def go() -> None:
        engine = create_async_engine(db_url)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            await seed_modulo_users(factory, "bootadmin@example.com:" + PASSWORD)
        finally:
            await engine.dispose()

    run_db(go)

    profiles = _profiles(db_url)
    assert len(profiles) == 1
    assert profiles[0][1] == "runner_docker"
    assert profiles[0][2] == BUNDLED_RUNNER_IMAGE_REF


def test_profile_owner_is_the_account_that_was_created(db_url: str) -> None:
    """The profile must be owned by a real account (FK), not a NULL placeholder."""
    _create_schema(db_url)

    _add_first_admin(db_url)

    async def go() -> tuple[uuid.UUID, uuid.UUID]:
        from farna.db.models.account import Account

        engine = create_async_engine(db_url)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                profile = (await session.execute(select(EnvironmentProfile))).scalars().one()
                account = (await session.execute(select(Account).where(Account.email == "first@example.com"))).scalars().one()
                return profile.account_id, account.id
        finally:
            await engine.dispose()

    profile_owner, account_id = run_db(go)
    assert profile_owner == account_id
