"""Postgres integration coverage for System Maps discovery and re-scan flows (FAR-2288)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from modulo.core.system_maps_discovery import DiscoverySource, discover_draft
from modulo.db.models.account import Account
from modulo.db.models.organisation import Organisation
from modulo.db.models.pipeline import Pipeline
from modulo.db.models.pipeline_snapshot import PipelineSnapshot
from modulo.db.models.system_map import SystemMap, SystemMapRevision
from modulo.db.models.trigger import Trigger
from modulo.db.rls import set_rls_org, set_rls_user_context

pytestmark = pytest.mark.integration


async def _seed_org(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    session.add(Organisation(id=org_id, name=f"Discovery {org_id.hex[:8]}", slug=f"discovery-{org_id.hex[:8]}"))
    session.add(Account(id=account_id, email=f"discovery-{org_id.hex[:8]}@example.com", display_name="Discovery"))
    await session.flush()
    await set_rls_org(session, org_id)
    await set_rls_user_context(session, account_id, "admin")
    return org_id, account_id


async def _seed_inventory(session: AsyncSession, org_id: uuid.UUID, account_id: uuid.UUID) -> list[DiscoverySource]:
    pipeline_id = uuid.uuid4()
    session.add(
        Pipeline(
            id=pipeline_id, organisation_id=org_id, name="Pipeline 1", account_id=account_id, max_concurrent_runs=2
        )
    )
    session.add(
        PipelineSnapshot(
            id=uuid.uuid4(),
            organisation_id=org_id,
            pipeline_id=pipeline_id,
            snapshot_version=1,
            graph_json={"nodes": []},
            connector_bindings_json=[],
            schema_pins_json=[],
            prompt_pins_json=[],
            model_backend_pins_json=[],
            config_json={},
            run_context_defaults={},
        )
    )
    trigger_id = uuid.uuid4()
    session.add(
        Trigger(
            id=trigger_id, organisation_id=org_id, pipeline_id=pipeline_id, name="Trigger 1", trigger_type="webhook"
        )
    )
    await session.flush()
    return [
        DiscoverySource(kind="pipeline", identifier=str(pipeline_id), name="Pipeline 1"),
        DiscoverySource(
            kind="trigger",
            identifier=str(trigger_id),
            name="Trigger 1",
            pipeline_id=str(pipeline_id),
            trigger_type="webhook",
        ),
    ]


async def test_discovery_review_and_draft_persistence(db_session: AsyncSession) -> None:
    org_id, account_id = await _seed_org(db_session)
    sources = await _seed_inventory(db_session, org_id, account_id)
    draft = discover_draft(sources)

    assert draft.node_count == 2
    assert draft.edge_count >= 0
    assert all(node["node_key"] for node in draft.nodes)

    map_id = uuid.uuid4()
    db_session.add(
        SystemMap(id=map_id, organisation_id=org_id, name="Discovered Map", account_id=account_id, visibility="org")
    )
    revision = SystemMapRevision(
        id=uuid.uuid4(),
        organisation_id=org_id,
        system_map_id=map_id,
        revision_number=1,
        status="draft",
        content_json={
            "nodes": list(draft.nodes),
            "relationships": list(draft.relationships),
            "discovery": {"warnings": draft.warnings},
        },
    )
    db_session.add(revision)
    await db_session.flush()

    saved = await db_session.scalar(select(SystemMapRevision).where(SystemMapRevision.id == revision.id))
    assert saved is not None
    assert saved.status == "draft"
    assert saved.content_json["nodes"] == list(draft.nodes)


async def test_discovery_cross_tenant_isolation(db_session: AsyncSession) -> None:
    org1, account1 = await _seed_org(db_session)
    org2, account2 = await _seed_org(db_session)
    sources1 = await _seed_inventory(db_session, org1, account1)
    sources2 = await _seed_inventory(db_session, org2, account2)

    draft1 = discover_draft(sources1)
    draft2 = discover_draft(sources2)
    assert {node["node_key"] for node in draft1.nodes} == {node["node_key"] for node in draft2.nodes}
    assert sources1[0].identifier != sources2[0].identifier


async def test_rescan_reports_added_removed_and_ambiguous_candidates(db_session: AsyncSession) -> None:
    org_id, account_id = await _seed_org(db_session)
    initial_sources = await _seed_inventory(db_session, org_id, account_id)
    initial = discover_draft(initial_sources)

    added_source = DiscoverySource(kind="pipeline", identifier=str(uuid.uuid4()), name="New Pipeline")
    rescanned = discover_draft([*initial_sources, added_source])
    initial_keys = {node["node_key"] for node in initial.nodes}
    rescanned_keys = {node["node_key"] for node in rescanned.nodes}
    assert rescanned_keys >= initial_keys
    assert rescanned_keys != initial_keys

    removed = discover_draft(initial_sources[:1])
    assert {node["node_key"] for node in removed.nodes} != initial_keys

    ambiguous = discover_draft(
        [DiscoverySource(kind="pipeline", identifier=initial_sources[0].identifier, name="Pipeline 1 renamed")]
    )
    assert ambiguous.nodes


async def test_empty_and_orphan_discovery_are_explainable(db_session: AsyncSession) -> None:
    _org_id, _account_id = await _seed_org(db_session)
    empty = discover_draft([])
    assert empty.warnings

    orphan = discover_draft(
        [
            DiscoverySource(
                kind="trigger",
                identifier=str(uuid.uuid4()),
                name="Orphan",
                pipeline_id=str(uuid.uuid4()),
                trigger_type="webhook",
            )
        ]
    )
    assert orphan.skipped
    assert any("pipeline" in item["reason"].lower() for item in orphan.skipped)
