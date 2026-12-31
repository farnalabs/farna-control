"""FAR-2935 — the seeded licence gate BLOCKS a real pipeline run.

Proves the production execution path end to end on SQLite: the seeded pipeline
graph is compiled by the real pipeline engine, its ``licence_gate`` node reads
the run's manifest snapshot, resolves the pipeline's collection install,
evaluates the policy + install-time baseline through ``run_gate`` (which records
the verdict), and raises when a NEW violation is introduced. A pre-existing
baseline violation does not block. No Docker, no model call.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import farna.db.models  # noqa: F401  (registers every mapper)
from farna.core.licence_gate.baseline import capture_baseline
from farna.core.licence_gate.content import (
    INVENTORY_INPUT_KEY,
    MANIFEST_INPUT_KEY,
    PIPELINE,
    VERDICT_INPUT_KEY,
)
from farna.core.licence_gate.errors import LicenceGateBlockedError, LicenceGateConfigurationError
from farna.core.licence_gate.policy import default_policy
from farna.core.licence_gate.scanner import Dependency
from farna.core.licence_gate.verdict import evaluate
from farna.core.pipeline_engine.graph_cache import build_graph_from_json
from farna.core.pipeline_engine.node_runner import _conformance_ctx_cv, make_licence_gate_fn, set_conformance_ctx
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.licence_gate import LicenceGateBaseline, LicenceGateVerdict, LicenceGateWaiver
from farna.db.models.organisation import Organisation
from farna.db.models.pipeline import Pipeline

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
_INSTALL_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a3")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a4")
_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

_TABLES = [
    Organisation.__table__,
    Account.__table__,
    CollectionInstall.__table__,
    Pipeline.__table__,
    LicenceGateBaseline.__table__,
    LicenceGateVerdict.__table__,
    LicenceGateWaiver.__table__,
]


@pytest_asyncio.fixture
async def engine(tmp_path) -> AsyncIterator[AsyncEngine]:
    created = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'licence_gate_e2e.db'}")
    async with created.begin() as conn:
        await conn.run_sync(lambda connection: Base.metadata.create_all(connection, tables=_TABLES))
    try:
        yield created
    finally:
        await created.dispose()


async def _seed(engine: AsyncEngine, *, baseline: bool) -> None:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session, session.begin():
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
        session.add(
            CollectionInstall(
                install_id=_INSTALL_ID,
                collection_id=uuid.uuid4(),
                collection_version="1.0",
                organisation_id=_ORG_ID,
                status="installed",
                created_by=_USER_ID,
            )
        )
        session.add(
            Pipeline(
                id=_PIPELINE_ID,
                organisation_id=_ORG_ID,
                name="Licence and Dependency Gate",
                account_id=_USER_ID,
                collection_install_id=_INSTALL_ID,
                graph_nodes_json=PIPELINE["graph_nodes"],
                workspace_id=uuid.uuid4(),
            )
        )
        if baseline:
            dependency = Dependency(name="package", version="1.0.0", licence="AGPL-3.0", manifest="requirements.txt")
            findings = evaluate((dependency,), default_policy(), (), now=_NOW).findings
            await capture_baseline(
                session,
                org_id=_ORG_ID,
                install_id=_INSTALL_ID,
                findings=findings,
                accepted=True,
                reason="accepted at install",
                now=_NOW,
            )


def _graph() -> dict:
    # ``agent_index`` is an IMPORT-time template field; the real install rewires
    # it to agent_id before compilation. Drop it here (the reporter is a stub in
    # this test because it has no model backend).
    nodes = [{key: value for key, value in node.items() if key != "agent_index"} for node in PIPELINE["graph_nodes"]]
    return {
        "nodes": nodes,
        "edges": [dict(edge) for edge in PIPELINE["edges"]],
    }


def _state(manifests: dict[str, str]) -> dict:
    return {
        "run_context": {
            "cancelled": False,
            "input": {MANIFEST_INPUT_KEY: manifests, INVENTORY_INPUT_KEY: {"package": "AGPL-3.0", "new": "AGPL-3.0"}},
        },
        "artifacts": [],
    }


async def _run(engine: AsyncEngine, manifests: dict[str, str]) -> dict:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    set_conformance_ctx(maker, _ORG_ID, None, _PIPELINE_ID, [], False)
    try:
        compiled = build_graph_from_json(_graph(), session_factory=maker, org_id=_ORG_ID)
        return await compiled.ainvoke(_state(manifests), {"configurable": {"thread_id": str(uuid.uuid4())}})
    finally:
        set_conformance_ctx(None, None, None, None)


async def _verdicts(engine: AsyncEngine) -> list[LicenceGateVerdict]:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        return list((await session.execute(select(LicenceGateVerdict))).scalars().all())


class TestSeededLicenceGateRun:
    async def test_a_baselined_violation_passes_and_records_a_pass(self, engine: AsyncEngine) -> None:
        await _seed(engine, baseline=True)

        result = await _run(engine, {"requirements.txt": "package==1.0.0\n"})

        verdict = result["run_context"][VERDICT_INPUT_KEY]
        assert verdict["verdict"] == "pass"
        assert verdict["baseline"][0]["package"] == "package"
        rows = await _verdicts(engine)
        assert len(rows) == 1
        assert rows[0].verdict == "pass"
        assert rows[0].policy_version == default_policy().version

    async def test_a_new_forbidden_licence_fails_the_node_and_records_the_blocking_verdict(self, engine: AsyncEngine) -> None:
        await _seed(engine, baseline=True)
        manifests = {"requirements.txt": "package==1.0.0\nnew==2.0.0\n"}

        with pytest.raises(LicenceGateBlockedError) as excinfo:
            await _run(engine, manifests)

        assert "new" in str(excinfo.value)
        rows = await _verdicts(engine)
        assert len(rows) == 1
        assert rows[0].verdict == "fail"
        assert rows[0].blocking_count == 1
        assert rows[0].baseline_count == 1
        recorded = json.loads(rows[0].output_text)
        assert [item["package"] for item in recorded["blocking"]] == ["new"]
        assert [item["package"] for item in recorded["baseline"]] == ["package"]

    async def test_without_a_baseline_the_existing_violation_blocks(self, engine: AsyncEngine) -> None:
        await _seed(engine, baseline=False)

        with pytest.raises(LicenceGateBlockedError):
            await _run(engine, {"requirements.txt": "package==1.0.0\n"})

        rows = await _verdicts(engine)
        assert len(rows) == 1
        assert rows[0].verdict == "fail"
        assert rows[0].baseline_count == 0

    async def test_a_missing_manifest_snapshot_fails_closed_without_recording(self, engine: AsyncEngine) -> None:
        await _seed(engine, baseline=True)

        with pytest.raises(LicenceGateConfigurationError, match="must be a non-empty mapping"):
            await _run(engine, {})

        assert await _count_verdicts(engine) == 0


async def _count_verdicts(engine: AsyncEngine) -> int:
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        return int((await session.execute(select(func.count()).select_from(LicenceGateVerdict))).scalar_one())


def _gate_node_fn():
    return make_licence_gate_fn({"id": "gate", "manifest_input_key": MANIFEST_INPUT_KEY, "licence_inventory_input_key": INVENTORY_INPUT_KEY})


def _input_state(input_value: object) -> dict:
    return {"run_context": {"cancelled": False, "input": input_value}, "artifacts": []}


class TestLicenceGateNodeConfig:
    async def test_input_must_be_an_object(self) -> None:
        with pytest.raises(LicenceGateConfigurationError, match="not an object"):
            await _gate_node_fn()(_input_state(["not-an-object"]))

    async def test_manifest_key_must_be_a_non_empty_mapping(self) -> None:
        with pytest.raises(LicenceGateConfigurationError, match="non-empty"):
            await _gate_node_fn()(_input_state({}))

    async def test_manifest_values_must_be_strings(self) -> None:
        with pytest.raises(LicenceGateConfigurationError, match="strings to strings"):
            await _gate_node_fn()(_input_state({MANIFEST_INPUT_KEY: {"package": 1}}))

    async def test_inventory_must_be_a_mapping(self) -> None:
        with pytest.raises(LicenceGateConfigurationError, match="licence_inventory' must be a mapping"):
            await _gate_node_fn()(_input_state({MANIFEST_INPUT_KEY: {"package": "MIT"}, INVENTORY_INPUT_KEY: ["bad"]}))

    async def test_no_conformance_context_fails_closed(self) -> None:
        _conformance_ctx_cv.set(None)
        with pytest.raises(LicenceGateConfigurationError, match="no run conformance context"):
            await _gate_node_fn()(_input_state({MANIFEST_INPUT_KEY: {"package": "MIT"}}))

    async def test_an_unknown_pipeline_fails_closed(self, engine: AsyncEngine) -> None:
        await _seed(engine, baseline=True)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        set_conformance_ctx(maker, _ORG_ID, None, uuid.uuid4(), [], False)

        with pytest.raises(LicenceGateConfigurationError, match="cannot resolve the pipeline"):
            await _gate_node_fn()(_input_state({MANIFEST_INPUT_KEY: {"package": "MIT"}}))

    async def test_a_pipeline_not_bound_to_an_install_fails_closed(self, engine: AsyncEngine) -> None:
        await _seed(engine, baseline=True)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session, session.begin():
            pipeline = await session.get(Pipeline, _PIPELINE_ID)
            assert pipeline is not None
            pipeline.collection_install_id = None
        set_conformance_ctx(maker, _ORG_ID, None, _PIPELINE_ID, [], False)

        with pytest.raises(LicenceGateConfigurationError, match="not bound to a collection install"):
            await _gate_node_fn()(_input_state({MANIFEST_INPUT_KEY: {"package": "MIT"}}))
