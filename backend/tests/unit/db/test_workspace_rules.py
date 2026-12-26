"""Persistence tests for the read-only workspace rules state (RULES-01/02).

Exercised against a real file-backed SQLite database: the workspace rules JSON
lives on the organisation row, and the ORM rejects any in-place change to the
compiled artefact fields while allowing repository source edits.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.workspace_rules import load_workspace_rules
from farna.db.models.organisation import Organisation
from farna.workspace_rules import (
    WorkspaceRulesArtefactImmutableError,
    parse_workspace_rules_state,
    workspace_rules_compiled_fields_changed,
)

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000011")


def _state(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "repository_url": "https://github.com/farnalabs/farna-control",
        "repository_ref": "main",
        "source_files": {".farna/resources/rules/house.md": "---\nkind: rule\nid: house\n---\n\nHouse rule.\n"},
        "compiled_artefact": {"stack_tuple": "python-uv-pytest", "digest": "sha256:" + "a" * 64},
        "compiled_artefact_digest": "sha256:" + "a" * 64,
        "pinned_digest": "sha256:" + "a" * 64,
        "compiled_at": "2026-12-24T12:00:00+00:00",
    }
    payload.update(overrides)
    return payload


@pytest.fixture
async def maker(tmp_path: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workspace_rules.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Organisation.__table__.create)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_maker
    finally:
        await engine.dispose()


async def _seed(maker: async_sessionmaker[AsyncSession], payload: dict[str, Any] | None = None) -> None:
    async with maker() as session, session.begin():
        session.add(Organisation(id=_ORG, name="Rules Org", slug="rules-org", workspace_rules_json=payload or _state()))


async def test_workspace_rules_persists_source_and_compiled_artefact(maker: async_sessionmaker[AsyncSession]) -> None:
    await _seed(maker)
    async with maker() as session:
        record = await load_workspace_rules(session, organisation_id=_ORG)
    assert record is not None
    assert record.repository_url == "https://github.com/farnalabs/farna-control"
    assert record.repository_ref == "main"
    assert record.compiled_artefact_digest == "sha256:" + "a" * 64
    assert record.pinned_digest == "sha256:" + "a" * 64
    assert record.compiled_artefact == {"stack_tuple": "python-uv-pytest", "digest": "sha256:" + "a" * 64}
    assert record.source_files[".farna/resources/rules/house.md"].startswith("---")
    assert record.compiled_at == datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


async def test_missing_organisation_returns_no_workspace_rules(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session:
        assert await load_workspace_rules(session, organisation_id=_ORG) is None


@pytest.mark.parametrize(
    ("field_name", "new_value"),
    [
        ("compiled_artefact", {"stack_tuple": "python-uv-pytest", "digest": "sha256:" + "b" * 64}),
        ("compiled_artefact_digest", "sha256:" + "b" * 64),
        ("pinned_digest", "sha256:" + "b" * 64),
        ("compiled_at", "2026-12-25T12:00:00+00:00"),
    ],
)
async def test_compiled_artefact_cannot_be_updated_in_place(
    maker: async_sessionmaker[AsyncSession],
    field_name: str,
    new_value: Any,
) -> None:
    await _seed(maker)
    async with maker() as session:
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        org.workspace_rules_json = _state(**{field_name: new_value})
        with pytest.raises(WorkspaceRulesArtefactImmutableError):
            await session.commit()
        await session.rollback()
    async with maker() as session:
        unchanged = await load_workspace_rules(session, organisation_id=_ORG)
    assert unchanged is not None
    assert unchanged.compiled_artefact_digest == "sha256:" + "a" * 64
    assert unchanged.pinned_digest == "sha256:" + "a" * 64


async def test_source_edit_leaves_compiled_artefact_unchanged(maker: async_sessionmaker[AsyncSession]) -> None:
    await _seed(maker)
    async with maker() as session, session.begin():
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        org.workspace_rules_json = _state(source_files={".farna/resources/rules/house.md": "changed repository source"})
    async with maker() as session:
        updated = await load_workspace_rules(session, organisation_id=_ORG)
    assert updated is not None
    assert updated.source_files[".farna/resources/rules/house.md"] == "changed repository source"
    assert updated.compiled_artefact_digest == "sha256:" + "a" * 64


def test_parse_workspace_rules_state_tolerates_malformed_payload() -> None:
    record = parse_workspace_rules_state("not-a-mapping")
    assert not record.source_files
    assert record.compiled_artefact is None
    assert record.compiled_at is None
    second = parse_workspace_rules_state({"repository_url": "", "source_files": "invalid", "compiled_at": "not-a-date"})
    assert second.repository_url is None
    assert not second.source_files
    assert second.compiled_at is None
    assert parse_workspace_rules_state({"compiled_at": 123}).compiled_at is None
    assert parse_workspace_rules_state({"repository_ref": "main"}).repository_ref == "main"
    assert parse_workspace_rules_state({"compiled_at": datetime(2026, 12, 24, 12, 0, tzinfo=UTC)}).compiled_at is not None


def test_compiled_fields_change_predicate_compares_each_field() -> None:
    assert not workspace_rules_compiled_fields_changed(_state(), _state())
    assert workspace_rules_compiled_fields_changed(_state(), _state(pinned_digest="sha256:" + "c" * 64))
    assert not workspace_rules_compiled_fields_changed(None, _state())


async def test_updating_other_organisation_fields_does_not_trigger_the_workspace_rules_guard(maker: async_sessionmaker[AsyncSession]) -> None:
    await _seed(maker)
    async with maker() as session, session.begin():
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        org.name = "Renamed Rules Org"
    async with maker() as session:
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
    assert org.name == "Renamed Rules Org"


async def test_first_recorded_compiled_artefact_may_be_set_once(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as session, session.begin():
        session.add(Organisation(id=_ORG, name="Rules Org", slug="rules-org", workspace_rules_json={}))
    async with maker() as session, session.begin():
        org = (await session.execute(select(Organisation).where(Organisation.id == _ORG))).scalar_one()
        org.workspace_rules_json = _state()
    async with maker() as session:
        record = await load_workspace_rules(session, organisation_id=_ORG)
    assert record is not None
    assert record.compiled_artefact_digest == "sha256:" + "a" * 64
