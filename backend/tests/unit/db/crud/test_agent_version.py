"""Unit coverage for frozen inline agent-version artefacts and dual-write helpers (FAR-3516)."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.db.crud.agent_version import (
    FROZEN_CONTENT_FIELDS,
    INLINE_AGENT_KIND,
    InlineVersionArtifacts,
    InlineVersionContent,
    append_published_version,
    build_inline_version_artifacts,
    build_inline_version_artifacts_for_agent,
    canonical_json_text,
    collect_taken_slugs,
    collision_safe_slug,
    create_initial_published_version,
    generate_unique_agent_slug,
    purge_agent_versions,
    purge_org_agent_data,
    purge_org_snippet_data,
    sha256_hex,
    slugify_agent_name,
)
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.base import Base

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_AGENT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_VERSION_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_MODEL_BACKEND_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_PARAMETER_SCHEMA_ID = uuid.UUID("00000000-0000-0000-0000-0000000000e1")
_INPUT_SCHEMA_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f1")
_OUTPUT_SCHEMA_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_TABLES = [Agent.__table__, AgentVersion.__table__]


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_TABLES))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as value:
        yield value
    await engine.dispose()


async def _seed_agent(
    session: AsyncSession,
    *,
    org_id: uuid.UUID = _ORG_ID,
    name: str = "PR Reviewer",
    slug: str | None = None,
    **overrides: object,
) -> Agent:
    agent = Agent(
        id=overrides.pop("id", uuid.uuid4()),
        organisation_id=org_id,
        account_id=overrides.pop("account_id", uuid.uuid4()),
        name=name,
        slug=slug,
        prompt_template=str(overrides.pop("prompt_template", "original prompt")),
        **overrides,
    )
    session.add(agent)
    await session.flush()
    return agent


def test_slugify_agent_name_normalises_truncates_and_falls_back() -> None:
    assert slugify_agent_name("PR Reviewer") == "pr-reviewer"
    assert slugify_agent_name("  Reviewer!! v2  ") == "reviewer-v2"
    assert slugify_agent_name("###") == "agent"
    long_trailing_hyphen = f"{'a' * 254}-b"
    slug = slugify_agent_name(long_trailing_hyphen)
    assert len(slug) == 254
    assert slug == "a" * 254


def test_collision_safe_slug_appends_suffixes_and_handles_empty_base() -> None:
    taken: set[str] = set()
    assert collision_safe_slug("pr-reviewer", taken) == "pr-reviewer"
    assert collision_safe_slug("pr-reviewer", {"pr-reviewer"}) == "pr-reviewer-2"
    assert collision_safe_slug("pr-reviewer", {"pr-reviewer", "pr-reviewer-2"}) == "pr-reviewer-3"
    assert collision_safe_slug("", set()) == "agent"
    long_base = "a" * 255
    collided = collision_safe_slug(long_base, {long_base})
    assert collided.endswith("-2")
    assert len(collided) <= 255


def test_canonical_json_and_sha256_preserve_unicode_and_sort_keys() -> None:
    text = canonical_json_text({"b": "caf\u00e9", "a": [1, 2]})
    assert text == '{"a":[1,2],"b":"caf\u00e9"}'
    assert sha256_hex(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert len(sha256_hex(text)) == 64


def test_build_inline_version_artifacts_freezes_every_field() -> None:
    artifacts = build_inline_version_artifacts(
        agent_id=_AGENT_ID,
        version_id=_VERSION_ID,
        organisation_id=_ORG_ID,
        version_no=1,
        source="migration",
        content=InlineVersionContent(
            prompt_template="Review \u2713",
            model_backend_id=_MODEL_BACKEND_ID,
            agent_commands=["pytest", "ruff"],
            token_budget=4096,
            parameter_schema_id=_PARAMETER_SCHEMA_ID,
            input_schema_id=_INPUT_SCHEMA_ID,
            input_schema_version="1.0",
            output_schema_id=_OUTPUT_SCHEMA_ID,
            output_schema_version="2.0",
            schema_profile="provider-strict",
            required_environment_capabilities=["docker", "gpu"],
        ),
    )
    assert isinstance(artifacts, InlineVersionArtifacts)
    resolved = artifacts.resolved_json
    assert resolved["schema_version"] == 1
    assert resolved["kind"] == INLINE_AGENT_KIND
    assert resolved["agent_id"] == str(_AGENT_ID)
    assert resolved["organisation_id"] == str(_ORG_ID)
    assert resolved["model_backend_id"] == str(_MODEL_BACKEND_ID)
    assert resolved["parameter_schema_id"] == str(_PARAMETER_SCHEMA_ID)
    assert resolved["input_schema_id"] == str(_INPUT_SCHEMA_ID)
    assert resolved["input_schema_version"] == "1.0"
    assert resolved["output_schema_id"] == str(_OUTPUT_SCHEMA_ID)
    assert resolved["output_schema_version"] == "2.0"
    assert resolved["prompt_template"] == "Review \u2713"
    assert resolved["agent_commands"] == ["pytest", "ruff"]
    assert resolved["token_budget"] == 4096
    assert resolved["schema_profile"] == "provider-strict"
    assert resolved["required_environment_capabilities"] == ["docker", "gpu"]
    assert not resolved["permissions"]
    assert not resolved["files"]
    assert not resolved["secret_refs"]
    assert resolved["provenance"]["source"] == "migration"
    assert artifacts.resolved_digest == sha256_hex(canonical_json_text(resolved))
    assert artifacts.bundle_digest == sha256_hex(artifacts.bundle_text)
    assert '"secretRefs"' not in artifacts.bundle_text
    assert '"agentVersionId":"' + str(_VERSION_ID) + '"' in artifacts.bundle_text
    assert '"versionNo":1' in artifacts.bundle_text
    assert '"promptTemplate":"Review \u2713"' in artifacts.bundle_text


def test_build_inline_version_artifacts_normalises_half_specified_schema_pairs() -> None:
    artifacts = build_inline_version_artifacts(
        agent_id=_AGENT_ID,
        version_id=_VERSION_ID,
        organisation_id=_ORG_ID,
        version_no=1,
        source="authored",
        content=InlineVersionContent(
            prompt_template="plain",
            input_schema_id=None,
            input_schema_version="latest",
            output_schema_id=_OUTPUT_SCHEMA_ID,
            output_schema_version=None,
        ),
    )
    resolved = artifacts.resolved_json
    assert resolved["input_schema_id"] is None
    assert resolved["input_schema_version"] is None
    assert resolved["output_schema_id"] is None
    assert resolved["output_schema_version"] is None
    assert '"inputSchemaVersion":null' in artifacts.bundle_text
    assert '"outputSchemaId":null' in artifacts.bundle_text


def test_build_inline_version_artifacts_defaults_and_source_affect_digest() -> None:
    minimal = build_inline_version_artifacts(
        agent_id=_AGENT_ID,
        version_id=_VERSION_ID,
        organisation_id=_ORG_ID,
        version_no=1,
        source="authored",
        content=InlineVersionContent(prompt_template="plain"),
    )
    authored_again = build_inline_version_artifacts(
        agent_id=_AGENT_ID,
        version_id=_VERSION_ID,
        organisation_id=_ORG_ID,
        version_no=1,
        source="authored",
        content=InlineVersionContent(prompt_template="plain"),
    )
    imported = build_inline_version_artifacts(
        agent_id=_AGENT_ID,
        version_id=_VERSION_ID,
        organisation_id=_ORG_ID,
        version_no=1,
        source="import",
        content=InlineVersionContent(prompt_template="plain"),
    )
    assert minimal.resolved_json["model_backend_id"] is None
    assert minimal.resolved_json["agent_commands"] is None
    assert not minimal.resolved_json["required_environment_capabilities"]
    assert minimal.resolved_digest == authored_again.resolved_digest
    assert minimal.resolved_digest != imported.resolved_digest


async def test_build_inline_version_artifacts_for_agent_matches_explicit_builder(session: AsyncSession) -> None:
    agent = await _seed_agent(
        session,
        prompt_template="agent prompt",
        model_backend_id=_MODEL_BACKEND_ID,
        agent_commands=["run"],
        token_budget=100,
        parameter_schema_id=_PARAMETER_SCHEMA_ID,
        input_schema_id=_INPUT_SCHEMA_ID,
        input_schema_version="1.0",
        output_schema_id=_OUTPUT_SCHEMA_ID,
        output_schema_version="1.0",
        schema_profile="verbatim",
        required_environment_capabilities=["cpu"],
    )
    from_agent = build_inline_version_artifacts_for_agent(agent, version_id=_VERSION_ID, version_no=1, source="migration")
    explicit = build_inline_version_artifacts(
        agent_id=agent.id,
        version_id=_VERSION_ID,
        organisation_id=agent.organisation_id,
        version_no=1,
        source="migration",
        content=InlineVersionContent(
            prompt_template="agent prompt",
            model_backend_id=_MODEL_BACKEND_ID,
            agent_commands=["run"],
            token_budget=100,
            parameter_schema_id=_PARAMETER_SCHEMA_ID,
            input_schema_id=_INPUT_SCHEMA_ID,
            input_schema_version="1.0",
            output_schema_id=_OUTPUT_SCHEMA_ID,
            output_schema_version="1.0",
            schema_profile="verbatim",
            required_environment_capabilities=["cpu"],
        ),
    )
    assert from_agent == explicit
    assert FROZEN_CONTENT_FIELDS[0] == "prompt_template"
    assert "required_environment_capabilities" in FROZEN_CONTENT_FIELDS


async def test_collect_taken_slugs_includes_soft_deleted_and_generates_unique_slug(session: AsyncSession) -> None:
    await _seed_agent(session, name="PR Reviewer", slug="pr-reviewer")
    await _seed_agent(session, name="Old Agent", slug="old-agent", deleted_at=datetime(2026, 1, 1, tzinfo=UTC))
    taken = await collect_taken_slugs(session, org_id=_ORG_ID)
    assert taken == {"pr-reviewer", "old-agent"}
    assert await generate_unique_agent_slug(session, org_id=_ORG_ID, name="PR Reviewer") == "pr-reviewer-2"
    assert await generate_unique_agent_slug(session, org_id=_ORG_ID, name="Brand New") == "brand-new"


async def test_create_initial_published_version_persists_frozen_fields(session: AsyncSession) -> None:
    agent = await _seed_agent(
        session,
        prompt_template="Review this",
        model_backend_id=_MODEL_BACKEND_ID,
        agent_commands=["pytest"],
        token_budget=2048,
        parameter_schema_id=_PARAMETER_SCHEMA_ID,
        input_schema_id=_INPUT_SCHEMA_ID,
        input_schema_version="1.0",
        output_schema_id=_OUTPUT_SCHEMA_ID,
        output_schema_version="1.0",
        schema_profile="provider-strict",
        required_environment_capabilities=["git"],
    )
    version = await create_initial_published_version(session, agent, source="migration")
    await session.refresh(agent)
    assert agent.current_version_id == version.id
    assert version.version_no == 1
    assert version.status == "published"
    assert version.kind == INLINE_AGENT_KIND
    assert version.source == "migration"
    assert version.parent_version_id is None
    assert version.harness is None
    assert version.prompt_template == "Review this"
    assert version.model_backend_id == _MODEL_BACKEND_ID
    assert version.agent_commands == ["pytest"]
    assert version.token_budget == 2048
    assert version.parameter_schema_id == _PARAMETER_SCHEMA_ID
    assert version.input_schema_id == _INPUT_SCHEMA_ID
    assert version.input_schema_version == "1.0"
    assert version.output_schema_id == _OUTPUT_SCHEMA_ID
    assert version.output_schema_version == "1.0"
    assert version.schema_profile == "provider-strict"
    assert version.required_environment_capabilities == ["git"]
    assert version.created_by == agent.account_id
    assert version.published_by == agent.account_id
    assert version.published_at is not None
    assert version.resolved_digest == sha256_hex(canonical_json_text(version.resolved_json))
    assert version.bundle_digest == sha256_hex(version.bundle_text)
    stored = (await session.execute(select(AgentVersion).where(AgentVersion.id == version.id))).scalar_one()
    assert stored.resolved_json["prompt_template"] == "Review this"
    assert stored.bundle_text == version.bundle_text


async def test_append_published_version_increments_and_moves_current(session: AsyncSession) -> None:
    agent = await _seed_agent(session, prompt_template="v1 prompt")
    v1 = await create_initial_published_version(session, agent, source="authored")
    agent.prompt_template = "v2 prompt"
    v2 = await append_published_version(session, agent, source="authored")
    assert v2.version_no == 2
    assert v2.prompt_template == "v2 prompt"
    assert v2.resolved_json["prompt_template"] == "v2 prompt"
    assert agent.current_version_id == v2.id
    assert v1.id != v2.id
    stored_v1 = (await session.execute(select(AgentVersion).where(AgentVersion.id == v1.id))).scalar_one()
    assert stored_v1.prompt_template == "v1 prompt"
    agent.prompt_template = "v3 prompt"
    v3 = await append_published_version(session, agent, source="authored")
    assert v3.version_no == 3
    assert agent.current_version_id == v3.id
    fresh_agent = await _seed_agent(session, prompt_template="direct prompt")
    first = await append_published_version(session, fresh_agent, source="authored")
    assert first.version_no == 1
    assert fresh_agent.current_version_id == first.id


async def test_purge_agent_versions_targets_selected_agents_and_toggles_setting() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(rowcount=2))
    deleted = await purge_agent_versions(session, org_id=_ORG_ID, agent_ids=[_AGENT_ID])
    assert deleted == 2
    assert session.execute.await_count == 6
    first_call = session.execute.await_args_list[0]
    last_call = session.execute.await_args_list[-1]
    assert first_call.args[1] == {"value": "on"}
    assert last_call.args[1] == {"value": "off"}


async def test_purge_org_agent_data_purges_whole_org_and_deletes_agents() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(rowcount=4))
    deleted = await purge_org_agent_data(session, org_id=_ORG_ID)
    assert deleted == 4
    assert session.execute.await_count == 7
    assert session.execute.await_args_list[-2].args[1] == {"value": "off"}
    assert session.execute.await_args_list[-1].args[0].is_delete


async def test_purge_agent_versions_failure_does_not_reset_aborted_transaction() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[MagicMock(), RuntimeError("purge failed"), MagicMock()])
    with pytest.raises(RuntimeError, match="purge failed"):
        await purge_agent_versions(session, org_id=_ORG_ID, agent_ids=[_AGENT_ID])
    assert session.execute.await_count == 2


async def test_purge_org_snippet_data_toggles_purge_and_deletes_in_order() -> None:
    session = AsyncMock()
    session.execute = AsyncMock(return_value=MagicMock(rowcount=3))
    deleted = await purge_org_snippet_data(session, org_id=_ORG_ID)
    assert deleted == 3
    assert session.execute.await_count == 8
    assert session.execute.await_args_list[0].args[1] == {"value": "on"}
    assert session.execute.await_args_list[-1].args[1] == {"value": "off"}


async def test_append_published_version_rejects_missing_agent(session: AsyncSession) -> None:
    ghost = Agent(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        account_id=uuid.uuid4(),
        name="ghost",
        prompt_template="ghost prompt",
    )
    with pytest.raises(ValueError, match="not found for organisation"):
        await append_published_version(session, ghost, source="authored")


async def test_append_published_version_flushes_pending_changes_with_autoflush_disabled() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_TABLES))
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            agent = await _seed_agent(session, prompt_template="old prompt")
            await create_initial_published_version(session, agent, source="authored")
            agent.prompt_template = "pending prompt"
            version = await append_published_version(session, agent, source="authored")
            await session.commit()
            assert version.version_no == 2
            assert version.prompt_template == "pending prompt"
            stored_agent = (await session.execute(select(Agent).where(Agent.id == agent.id))).scalar_one()
            assert stored_agent.prompt_template == "pending prompt"
    finally:
        await engine.dispose()


async def test_append_published_version_records_authenticated_actor(session: AsyncSession) -> None:
    agent = await _seed_agent(session, prompt_template="v1")
    creator_id = agent.account_id
    actor_id = uuid.uuid4()
    v1 = await create_initial_published_version(session, agent, source="authored")
    assert v1.created_by == creator_id
    assert v1.published_by == creator_id
    agent.prompt_template = "v2"
    v2 = await append_published_version(session, agent, source="authored", actor_account_id=actor_id)
    assert v2.created_by == actor_id
    assert v2.published_by == actor_id
    assert v2.prompt_template == "v2"
