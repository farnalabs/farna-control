"""Unit tests for the ``diff_policy`` runtime wiring.

Covers reported-set extraction, GitHub observation target extraction, observed
changed-set fetch through a fake ConnectorHub/connector, observed-over-reported
resolution with honest fallback provenance, the default run-context resolver,
and the check-loop wiring that persists changed-set Evidence alongside the
check result.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.connectors.base import ConnectorResult
from farna.core.pipeline_engine import check_persist_order, diff_policy_wiring
from farna.core.pipeline_engine.check_persist_order import CheckDefDTO, run_checks_persist_before_decide
from farna.core.pipeline_engine.decorator import set_connector_hub
from farna.core.pipeline_engine.diff_policy_wiring import (
    DiffPolicyCheckContext,
    build_diff_policy_check_context,
    extract_github_observation_target,
    extract_reported_changed_files,
    fetch_observed_changed_set,
    resolve_run_diff_policy_changed_set,
)

SHA = "a" * 40
BASE_SHA = "b" * 40
OWNER = uuid.uuid4()


class _FakeConnector:
    def __init__(self, result: Any = None, *, exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.queries: list[Any] = []

    async def query(self, query: Any) -> Any:
        self.queries.append(query)
        if self.exc is not None:
            raise self.exc
        return self.result


class _SequenceConnector:
    def __init__(self, results: list[ConnectorResult]) -> None:
        self.results = list(results)
        self.queries: list[Any] = []

    async def query(self, query: Any) -> ConnectorResult:
        self.queries.append(query)
        return self.results.pop(0)


class _FakeHub:
    def __init__(self, connectors: dict[uuid.UUID, Any], *, denied: set[uuid.UUID] | None = None) -> None:
        self._connectors = connectors
        self._denied = denied or set()
        self.requested_operations: list[str | None] = []

    def connector_ids_of_type(self, connector_type: str) -> list[uuid.UUID]:
        if connector_type != "github":
            return []
        return list(self._connectors)

    def get(self, connector_id: uuid.UUID, *, operation: str | None = None) -> Any:
        self.requested_operations.append(operation)
        if connector_id in self._denied:
            raise RuntimeError("connector unavailable")
        return self._connectors[connector_id]


def _github_payload() -> dict[str, Any]:
    return {
        "repository": {"full_name": "acme/repo"},
        "pull_request": {"base": {"sha": BASE_SHA}, "head": {"sha": SHA}},
    }


# ---------------------------------------------------------------------------
# Reported set extraction
# ---------------------------------------------------------------------------


def test_reported_set_is_built_from_changed_files() -> None:
    changed = extract_reported_changed_files({"changed_files": ["src/a.py", "  ", "src\\\\b.py"]})
    assert changed is not None
    assert changed.provenance == "reported"
    assert changed.source == "agent_output"
    assert changed.files == ("src/a.py", "src\\\\b.py")


def test_reported_set_missing_changed_files_is_none() -> None:
    assert extract_reported_changed_files({"output": "no list"}) is None
    assert extract_reported_changed_files("not a mapping") is None


def test_reported_set_bare_string_is_none() -> None:
    assert extract_reported_changed_files({"changed_files": "src/a.py"}) is None


def test_reported_set_non_list_shape_is_none() -> None:
    assert extract_reported_changed_files({"changed_files": {"src": "a.py"}}) is None


def test_reported_set_explicit_none_is_none() -> None:
    assert extract_reported_changed_files({"changed_files": None}) is None


def test_reported_set_non_string_entry_is_none() -> None:
    assert extract_reported_changed_files({"changed_files": ["src/a.py", 7]}) is None


# ---------------------------------------------------------------------------
# GitHub observation target extraction
# ---------------------------------------------------------------------------


def test_observation_target_reads_repository_and_pinned_base_and_head() -> None:
    assert extract_github_observation_target(_github_payload()) == ("acme/repo", BASE_SHA, SHA)


def test_observation_target_without_base_keeps_none_base() -> None:
    payload = {"repository": {"full_name": "acme/repo"}, "pull_request": {"head": {"sha": SHA}}}
    assert extract_github_observation_target(payload) == ("acme/repo", None, SHA)


def test_observation_target_rejects_branch_name_as_base_sha() -> None:
    payload = {
        "repository": {"full_name": "acme/repo"},
        "pull_request": {"base": {"sha": "main"}, "head": {"sha": SHA}},
    }
    assert extract_github_observation_target(payload) is None


def test_observation_target_rejects_missing_or_non_mapping_base() -> None:
    missing_sha = {"repository": {"full_name": "acme/repo"}, "pull_request": {"base": {}, "head": {"sha": SHA}}}
    non_mapping = {"repository": {"full_name": "acme/repo"}, "pull_request": {"base": "main", "head": {"sha": SHA}}}
    assert extract_github_observation_target(missing_sha) is None
    assert extract_github_observation_target(non_mapping) is None


def test_observation_target_walks_nested_payload() -> None:
    nested = {"event": {"payload": _github_payload()}}
    assert extract_github_observation_target(None, nested) == ("acme/repo", BASE_SHA, SHA)


def test_observation_target_rejects_branch_name_as_sha() -> None:
    payload = {"repository": {"full_name": "acme/repo"}, "pull_request": {"head": {"sha": "main"}}}
    assert extract_github_observation_target(payload) is None


def test_observation_target_rejects_short_sha() -> None:
    payload = {"repository": {"full_name": "acme/repo"}, "pull_request": {"head": {"sha": "abc1234"}}}
    assert extract_github_observation_target(payload) is None


def test_observation_target_rejects_non_mapping_repository() -> None:
    payload = {"repository": "acme/repo", "pull_request": {"head": {"sha": SHA}}}
    assert extract_github_observation_target(payload) is None


def test_observation_target_rejects_non_string_sha() -> None:
    payload = {"repository": {"full_name": "acme/repo"}, "pull_request": {"head": {"sha": 123}}}
    assert extract_github_observation_target(payload) is None


def test_observation_target_rejects_invalid_repo_full_name() -> None:
    payload = {"repository": {"full_name": "not a repo"}, "pull_request": {"head": {"sha": SHA}}}
    assert extract_github_observation_target(payload) is None


def test_observation_target_finds_payload_inside_a_list() -> None:
    assert extract_github_observation_target({"events": [_github_payload()]}) == ("acme/repo", BASE_SHA, SHA)


def test_observation_target_walks_past_non_matching_list_items_and_empty_lists() -> None:
    assert extract_github_observation_target([]) is None
    assert extract_github_observation_target({"events": [{"note": "none"}]}) is None
    assert extract_github_observation_target({"events": [{"note": "none"}, _github_payload()]}) == (
        "acme/repo",
        BASE_SHA,
        SHA,
    )


def test_observation_target_ignores_scalar_and_too_deep_payloads() -> None:
    assert extract_github_observation_target("scalar", 42) is None
    deep: Any = _github_payload()
    for _ in range(8):
        deep = {"wrapped": deep}
    assert extract_github_observation_target(deep) is None


# ---------------------------------------------------------------------------
# Observed fetch
# ---------------------------------------------------------------------------


async def test_fetch_observed_changed_set_returns_observed_set_with_commit_sha() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "src/a.py"}, {"path": "src/b.py"}]))
    hub = _FakeHub({cid: connector})

    observed = await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub)

    assert observed is not None
    assert observed.provenance == "observed"
    assert observed.source == "vcs_connector"
    assert observed.commit_sha == SHA
    assert observed.files == ("src/a.py", "src/b.py")
    assert connector.queries[0].resource == "commit_files"
    assert connector.queries[0].filters == {"repo": "acme/repo", "ref": SHA}
    assert hub.requested_operations == ["read"]


async def test_fetch_observed_changed_set_includes_rename_previous_path() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(
        ConnectorResult(records=[{"path": "src/new.py", "status": "renamed", "previous_path": "infra/old.py"}]),
    )
    hub = _FakeHub({cid: connector})

    observed = await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub)

    assert observed is not None
    assert observed.files == ("src/new.py", "infra/old.py")
    assert observed.normalized_files() == ("infra/old.py", "src/new.py")


async def test_fetch_observed_changed_set_rejects_non_string_previous_path() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "src/new.py", "previous_path": 7}]))
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_does_not_duplicate_same_previous_path() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "src/a.py", "previous_path": "src/a.py"}]))
    hub = _FakeHub({cid: connector})

    observed = await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub)

    assert observed is not None
    assert observed.files == ("src/a.py",)


async def test_fetch_observed_changed_set_uses_pinned_compare_when_base_sha_present() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "src/a.py"}, {"path": "src/b.py"}]))
    hub = _FakeHub({cid: connector})

    observed = await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, base_sha=BASE_SHA, hub=hub)

    assert observed is not None
    assert observed.files == ("src/a.py", "src/b.py")
    assert observed.commit_sha == SHA
    assert connector.queries[0].resource == "compare_files"
    assert connector.queries[0].filters == {"repo": "acme/repo", "base": BASE_SHA, "head": SHA}


async def test_fetch_observed_changed_set_collects_every_page() -> None:
    cid = uuid.uuid4()
    connector = _SequenceConnector(
        [
            ConnectorResult(records=[{"path": "src/a.py"}], next_cursor="100"),
            ConnectorResult(records=[{"path": "src/b.py"}]),
        ],
    )
    hub = _FakeHub({cid: connector})

    observed = await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub)

    assert observed is not None
    assert observed.files == ("src/a.py", "src/b.py")
    assert [query.cursor for query in connector.queries] == [None, "100"]


async def test_fetch_observed_changed_set_rejects_repeated_cursor() -> None:
    cid = uuid.uuid4()
    connector = _SequenceConnector(
        [
            ConnectorResult(records=[{"path": "src/a.py"}], next_cursor="1"),
            ConnectorResult(records=[{"path": "src/b.py"}], next_cursor="1"),
        ],
    )
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_rejects_unbounded_pagination(monkeypatch: Any) -> None:
    cid = uuid.uuid4()
    connector = _SequenceConnector([ConnectorResult(records=[{"path": "src/a.py"}], next_cursor="2")])
    hub = _FakeHub({cid: connector})
    monkeypatch.setattr(diff_policy_wiring, "_MAX_OBSERVED_PAGES", 1)

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_skips_truncated_response() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(
        ConnectorResult(records=[{"path": "src/a.py"}], metadata={"files_truncated": True}),
    )
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_falls_through_failed_connector() -> None:
    bad_id = uuid.uuid4()
    good_id = uuid.uuid4()
    bad = _FakeConnector(exc=RuntimeError("boom"))
    good = _FakeConnector(ConnectorResult(records=[{"path": "src/a.py"}]))
    hub = _FakeHub({bad_id: bad, good_id: good})

    observed = await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub)

    assert observed is not None
    assert observed.files == ("src/a.py",)
    assert len(bad.queries) == 1
    assert len(good.queries) == 1


async def test_fetch_observed_changed_set_returns_none_without_hub() -> None:
    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=None) is None


async def test_fetch_observed_changed_set_skips_denied_connector() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "src/a.py"}]))
    hub = _FakeHub({cid: connector}, denied={cid})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None
    assert not connector.queries


async def test_fetch_observed_changed_set_rejects_malformed_records() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"no_path": "x"}]))
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_rejects_non_list_records() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records="not-a-list"))  # type: ignore[arg-type]
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_rejects_non_mapping_record() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=["src/a.py"]))  # type: ignore[list-item]
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_rejects_empty_path_record() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "   "}]))
    hub = _FakeHub({cid: connector})

    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


async def test_fetch_observed_changed_set_returns_none_when_connector_lookup_raises() -> None:
    hub = _FakeHub({})

    def _boom(_connector_type: str) -> list[uuid.UUID]:
        raise RuntimeError("hub broken")

    hub.connector_ids_of_type = _boom  # type: ignore[method-assign]
    assert await fetch_observed_changed_set(repo="acme/repo", commit_sha=SHA, hub=hub) is None


# ---------------------------------------------------------------------------
# Context build: observed wins, reported fallback, fail closed
# ---------------------------------------------------------------------------


async def test_build_context_prefers_observed_over_reported() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    hub = _FakeHub({cid: connector})

    context = await build_diff_policy_check_context(
        output={"changed_files": ["src/a.py"]},
        observation_payload=_github_payload(),
        owner_team_id=OWNER,
        hub=hub,
    )

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.resolved.evaluated_provenance == "observed"
    assert context.resolved.evaluated.files == ("infra/db.py",)
    assert context.resolved.reported is not None
    assert context.resolved.reported.files == ("src/a.py",)
    assert context.resolved.drift == ("infra/db.py", "src/a.py")
    assert connector.queries[0].resource == "compare_files"
    assert connector.queries[0].filters == {"repo": "acme/repo", "base": BASE_SHA, "head": SHA}


async def test_build_context_ignores_github_shape_in_agent_output() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    hub = _FakeHub({cid: connector})
    spoofed_output = {**_github_payload(), "changed_files": ["src/a.py"]}

    context = await build_diff_policy_check_context(
        output=spoofed_output,
        observation_payload=None,
        owner_team_id=OWNER,
        hub=hub,
    )

    assert context is not None
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    assert context.resolved.evaluated.files == ("src/a.py",)
    assert not connector.queries


async def test_build_context_falls_back_to_reported_without_observed_target() -> None:
    context = await build_diff_policy_check_context(
        output={"changed_files": ["src/a.py"]},
        observation_payload={"note": "no github payload"},
        owner_team_id=OWNER,
        hub=None,
    )

    assert context is not None
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    assert context.resolved.evaluated.files == ("src/a.py",)


async def test_build_context_ignores_branch_name_as_observation_anchor() -> None:
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    hub = _FakeHub({cid: connector})
    payload = {"repository": {"full_name": "acme/repo"}, "pull_request": {"head": {"sha": "main"}}}

    context = await build_diff_policy_check_context(
        output={"changed_files": ["src/a.py"]},
        observation_payload=payload,
        owner_team_id=OWNER,
        hub=hub,
    )

    assert context is not None
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    assert not connector.queries


async def test_build_context_returns_none_when_no_set_is_available() -> None:
    context = await build_diff_policy_check_context(
        output={"no_changed_files": True},
        observation_payload=None,
        owner_team_id=OWNER,
        hub=None,
    )
    assert context is None


async def test_build_context_returns_none_when_resolution_raises(monkeypatch: Any) -> None:
    from farna.core.check_engine.changed_sets import ChangedSetResolutionError

    def _raise(**_kwargs: Any) -> Any:
        raise ChangedSetResolutionError("bad state")

    monkeypatch.setattr(diff_policy_wiring, "resolve_changed_set", _raise)
    context = await build_diff_policy_check_context(
        output={"changed_files": ["src/a.py"]},
        observation_payload=None,
        owner_team_id=OWNER,
        hub=None,
    )
    assert context is None


# ---------------------------------------------------------------------------
# Default run-context resolver reads the run row + connector hub
# ---------------------------------------------------------------------------


class _Row:
    def __init__(self, input_payload: Any, owner_team_id: uuid.UUID | None, **fields: Any) -> None:
        defaults: dict[str, Any] = {
            "trigger_id": None,
            "stored_trigger_type": "webhook",
            "alert_provider": None,
            "trigger_id_check": fields.get("trigger_id"),
            "trigger_stored_trigger_type": "webhook",
            "trigger_alert_provider": None,
            "trigger_config_json": {},
            "trigger_event_id": uuid.uuid4() if fields.get("trigger_id") is not None else None,
            "trigger_event_run_id": None,
            "trigger_event_trigger_id": fields.get("trigger_id"),
            "trigger_event_stored_trigger_type": "webhook",
            "trigger_event_alert_provider": None,
            "trigger_event_validation_result": "accepted",
            "webhook_raw_payload": None,
        }
        defaults.update(fields)
        self.input_payload = input_payload
        self.owner_team_id = owner_team_id
        for key, value in defaults.items():
            setattr(self, key, value)


def _session_with_row(row: Any) -> MagicMock:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=session)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    result = MagicMock()
    result.first = MagicMock(return_value=row)
    session.execute = AsyncMock(return_value=result)
    return session


def _factory(session: MagicMock) -> Any:
    @asynccontextmanager
    async def _cm():
        yield session

    return _cm


async def test_default_resolver_reads_run_input_and_owner_team(monkeypatch: Any) -> None:
    run_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    row = _Row(
        _github_payload(),
        OWNER,
        trigger_id=trigger_id,
        trigger_event_run_id=run_id,
    )
    session = _session_with_row(row)
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.evaluated_provenance == "observed"
    assert context.resolved.evaluated.files == ("infra/db.py",)
    assert context.resolved.observed is not None
    assert context.resolved.observed.commit_sha == SHA
    assert context.resolved.observed.repo == "acme/repo"
    assert connector.queries[0].resource == "compare_files"
    assert connector.queries[0].filters == {"repo": "acme/repo", "base": BASE_SHA, "head": SHA}


async def test_default_resolver_manual_run_with_forged_github_payload_never_queries_connector(monkeypatch: Any) -> None:
    run_id = uuid.uuid4()
    row = _Row(
        _github_payload(),
        OWNER,
        trigger_id=uuid.uuid4(),
        stored_trigger_type="manual",
        trigger_event_run_id=run_id,
    )
    session = _session_with_row(row)
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    assert context.resolved.evaluated.files == ("src/a.py",)
    assert not connector.queries


async def test_default_resolver_webhook_origin_without_violation_keeps_owner_and_evidence(
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = uuid.uuid4()
    row = _Row(
        _github_payload(),
        OWNER,
        trigger_id=uuid.uuid4(),
        trigger_event_run_id=run_id,
        trigger_event_validation_result="rejected",
    )
    session = _session_with_row(row)
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    caplog.set_level(logging.WARNING, logger="farna.core.pipeline_engine.diff_policy_wiring")
    set_connector_hub(None)
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.run_context_missing" not in messages


def _webhook_base_row(run_id: uuid.UUID) -> _Row:
    return _Row(
        _github_payload(),
        OWNER,
        trigger_id=uuid.uuid4(),
        trigger_event_run_id=run_id,
    )


async def test_default_resolver_missing_webhook_anchor_keeps_owner_and_evidence(
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = uuid.uuid4()
    base_row = _webhook_base_row(run_id)
    session = _session_with_row(base_row)
    session.execute.return_value.first = MagicMock(side_effect=[base_row, None])
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    caplog.set_level(logging.WARNING, logger="farna.core.pipeline_engine.diff_policy_wiring")
    set_connector_hub(None)
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.run_context_missing" not in messages


async def test_default_resolver_webhook_anchor_read_failure_keeps_owner_and_evidence(
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = uuid.uuid4()
    base_row = _webhook_base_row(run_id)
    session = _session_with_row(base_row)
    first_result = MagicMock()
    first_result.first = MagicMock(return_value=base_row)
    session.execute = AsyncMock(side_effect=[first_result, RuntimeError("anchor read failed")])
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    caplog.set_level(logging.WARNING, logger="farna.core.pipeline_engine.diff_policy_wiring")
    set_connector_hub(None)
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.webhook_anchor_read_failed" in messages
    assert "diff_policy.run_context_missing" not in messages


async def test_default_resolver_mapped_webhook_input_uses_platform_raw_payload(monkeypatch: Any) -> None:
    run_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    row = _Row(
        {"repo": "acme/repo", "sha": SHA},
        OWNER,
        trigger_id=trigger_id,
        trigger_event_run_id=run_id,
        webhook_raw_payload=_github_payload(),
    )
    session = _session_with_row(row)
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.resolved.evaluated_provenance == "observed"
    assert context.resolved.evaluated.files == ("infra/db.py",)
    assert connector.queries[0].filters == {"repo": "acme/repo", "base": BASE_SHA, "head": SHA}


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"trigger_id": None}, id="missing-trigger-id"),
        pytest.param({"stored_trigger_type": "manual"}, id="manual-run"),
        pytest.param({"alert_provider": "sentry"}, id="alert-run"),
        pytest.param({"trigger_id_check": uuid.UUID("00000000-0000-0000-0000-000000000001")}, id="trigger-id-mismatch"),
        pytest.param({"trigger_stored_trigger_type": "manual"}, id="manual-trigger"),
        pytest.param({"trigger_alert_provider": "sentry"}, id="alert-trigger"),
        pytest.param({"trigger_config_json": {"tracker_provider": "linear"}}, id="non-github-tracker"),
        pytest.param({"trigger_event_id": None}, id="missing-event"),
        pytest.param({"trigger_event_run_id": uuid.UUID("00000000-0000-0000-0000-000000000002")}, id="event-run-mismatch"),
        pytest.param({"trigger_event_trigger_id": uuid.UUID("00000000-0000-0000-0000-000000000003")}, id="event-trigger-mismatch"),
        pytest.param({"trigger_event_stored_trigger_type": "manual"}, id="event-type-mismatch"),
        pytest.param({"trigger_event_alert_provider": "sentry"}, id="event-alert"),
        pytest.param({"trigger_event_validation_result": "rejected"}, id="event-not-accepted"),
    ],
)
def test_verified_webhook_observation_payload_rejects_untrusted_origin(overrides: dict[str, Any]) -> None:
    run_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    fields: dict[str, Any] = {"trigger_id": trigger_id, "trigger_event_run_id": run_id}
    fields.update(overrides)
    row = _Row(_github_payload(), OWNER, **fields)
    assert diff_policy_wiring._verified_webhook_observation_payload(row, run_id=run_id) is None


def test_verified_webhook_observation_payload_allows_non_mapping_trigger_config() -> None:
    run_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    row = _Row(
        _github_payload(),
        OWNER,
        trigger_id=trigger_id,
        trigger_event_run_id=run_id,
        trigger_config_json=None,
    )
    assert diff_policy_wiring._verified_webhook_observation_payload(row, run_id=run_id) == _github_payload()


def test_verified_webhook_observation_payload_requires_mapping_payload() -> None:
    run_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    raw_bad = _Row(
        {"note": "mapped"},
        OWNER,
        trigger_id=trigger_id,
        trigger_event_run_id=run_id,
        webhook_raw_payload="not-a-mapping",
    )
    assert diff_policy_wiring._verified_webhook_observation_payload(raw_bad, run_id=run_id) == {"note": "mapped"}
    input_bad = _Row("not-a-mapping", OWNER, trigger_id=trigger_id, trigger_event_run_id=run_id)
    assert diff_policy_wiring._verified_webhook_observation_payload(input_bad, run_id=run_id) is None


async def test_default_resolver_without_run_context_falls_back_to_reported() -> None:
    set_connector_hub(None)
    context = await resolve_run_diff_policy_changed_set(
        output={"changed_files": ["src/a.py"]},
        run_id=None,
        org_id=None,
        session_factory=None,
    )
    assert context is not None
    assert context.resolved.evaluated_provenance == "reported"
    assert context.owner_team_id is None


async def test_default_resolver_handles_missing_run_row(monkeypatch: Any) -> None:
    session = _session_with_row(None)
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    set_connector_hub(None)
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)
    assert context is not None
    assert context.owner_team_id is None
    assert context.skip_evidence is True
    assert context.resolved.evaluated_provenance == "reported"


async def test_default_resolver_handles_tuple_row_and_owner_string(monkeypatch: Any) -> None:
    session = _session_with_row(({"note": "no github"}, str(OWNER)))
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    set_connector_hub(None)
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)
    assert context is not None
    assert context.owner_team_id == OWNER


async def test_default_resolver_ignores_invalid_owner_team(monkeypatch: Any) -> None:
    session = _session_with_row((None, "not-a-uuid"))
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    set_connector_hub(None)
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            session_factory=_factory(session),
        )
    finally:
        set_connector_hub(None)
    assert context is not None
    assert context.owner_team_id is None


async def test_default_resolver_logs_and_continues_when_run_read_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _BrokenSession:
        async def __aenter__(self) -> Self:
            raise RuntimeError("db down")

        async def __aexit__(self, *_args: object) -> bool:
            return False

    def _broken_factory() -> _BrokenSession:
        return _BrokenSession()

    caplog.set_level(logging.WARNING, logger="farna.core.pipeline_engine.diff_policy_wiring")
    set_connector_hub(None)
    context = await resolve_run_diff_policy_changed_set(
        output={"changed_files": ["src/a.py"]},
        run_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        session_factory=_broken_factory,
    )
    assert context is not None
    assert context.owner_team_id is None
    assert context.skip_evidence is True
    assert context.resolved.evaluated_provenance == "reported"
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.run_context_read_failed" in messages
    assert "diff_policy.run_context_missing" not in messages


async def test_default_resolver_real_db_manual_run_keeps_owner_and_reported_fallback(
    seeded_manual_run_db: tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID],
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory, run_id, org_id = seeded_manual_run_db
    caplog.set_level(logging.WARNING, logger="farna.core.pipeline_engine.diff_policy_wiring")
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=org_id,
            session_factory=factory,
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.observed is None
    assert context.resolved.evaluated_provenance == "reported"
    assert context.resolved.evaluated.files == ("src/a.py",)
    assert not connector.queries
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.run_context_missing" not in messages
    assert "diff_policy.run_context_read_failed" not in messages


async def test_load_webhook_anchor_row_returns_accepted_platform_payload_from_real_db(
    seeded_webhook_run_db: tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, dict[str, Any]],
) -> None:
    factory, run_id, org_id, accepted_payload = seeded_webhook_run_db
    async with factory() as session:
        row = await diff_policy_wiring._load_webhook_anchor_row(session, run_id=run_id, org_id=org_id)

    assert row is not None
    assert diff_policy_wiring._verified_webhook_observation_payload(row, run_id=run_id) == accepted_payload


async def test_default_resolver_real_db_webhook_uses_platform_payload_and_ignores_rejected_events(
    seeded_webhook_run_db: tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, dict[str, Any]],
) -> None:
    factory, run_id, org_id, accepted_payload = seeded_webhook_run_db
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    try:
        context = await resolve_run_diff_policy_changed_set(
            output={"changed_files": ["src/a.py"]},
            run_id=run_id,
            org_id=org_id,
            session_factory=factory,
        )
    finally:
        set_connector_hub(None)

    assert context is not None
    assert context.owner_team_id == OWNER
    assert context.skip_evidence is False
    assert context.resolved.evaluated_provenance == "observed"
    assert context.resolved.evaluated.files == ("infra/db.py",)
    assert connector.queries[0].resource == "compare_files"
    assert connector.queries[0].filters == {
        "repo": accepted_payload["repository"]["full_name"],
        "base": BASE_SHA,
        "head": SHA,
    }


# ---------------------------------------------------------------------------
# Check-loop wiring: evaluation + Evidence persistence
# ---------------------------------------------------------------------------


def _diff_policy_def(
    *,
    name: str = "diff-policy-check",
    node_id: str | None = None,
    org_id: uuid.UUID | None = None,
) -> CheckDefDTO:
    return CheckDefDTO(
        id=uuid.uuid4(),
        org_id=org_id or uuid.uuid4(),
        name=name,
        check_type="diff_policy",
        config={"forbidden": ["infra/**"]},
        failure_behaviour="warn",
        node_id=node_id or str(uuid.uuid4()),
    )


def _recording_session() -> MagicMock:
    session = MagicMock()
    added: list[Any] = []
    session.add = MagicMock(side_effect=added.append)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=session)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    session.begin = MagicMock(return_value=begin_cm)
    session.flush = AsyncMock()
    session.added_rows = added
    return session


def _evidence_map(rows: list[Any]) -> dict[str, Any]:
    return {row.key: row.value for row in rows}


def _sqlite_diff_policy_tables() -> list[Any]:
    from farna.db.models.base import Base
    from farna.db.models.check_result import CheckResult as CheckResultModel
    from farna.db.models.evidence import Evidence
    from farna.db.models.run import Run
    from farna.db.models.trigger import Trigger
    from farna.db.models.trigger_event import TriggerEvent
    from farna.db.models.webhook import WebhookPayload

    wanted = {
        Run.__table__,
        Trigger.__table__,
        TriggerEvent.__table__,
        WebhookPayload.__table__,
        Evidence.__table__,
        CheckResultModel.__table__,
    }
    return [table for table in Base.metadata.sorted_tables if table in wanted]


@pytest.fixture
async def seeded_manual_run_db() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID]]:
    from farna.db.models.base import Base
    from farna.db.models.run import Run

    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_sqlite_diff_policy_tables()))
        await connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=uuid.uuid4(),
                snapshot_id=uuid.uuid4(),
                trigger_type="manual",
                status="running",
                run_number=1,
                owner_team_id=OWNER,
                input_hash="a" * 64,
                langgraph_thread_id=f"thread-{run_id}",
                input_payload=_github_payload(),
            )
        )
        await session.flush()
    try:
        yield maker, run_id, org_id
    finally:
        await engine.dispose()


@pytest.fixture
async def seeded_webhook_run_db() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID, dict[str, Any]]]:
    from farna.db.models.base import Base
    from farna.db.models.run import Run
    from farna.db.models.trigger import Trigger
    from farna.db.models.trigger_event import TriggerEvent
    from farna.db.models.webhook import WebhookPayload

    engine = create_async_engine("sqlite+aiosqlite://", echo=False)
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync_connection: Base.metadata.create_all(sync_connection, tables=_sqlite_diff_policy_tables()))
        await connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    run_id = uuid.uuid4()
    org_id = uuid.uuid4()
    trigger_id = uuid.uuid4()
    accepted_payload: dict[str, Any] = {
        "repository": {"full_name": "acme/webhook-repo"},
        "pull_request": {"base": {"sha": BASE_SHA}, "head": {"sha": SHA}},
    }
    rejected_payload: dict[str, Any] = {
        "repository": {"full_name": "acme/rejected-repo"},
        "pull_request": {"base": {"sha": BASE_SHA}, "head": {"sha": "f" * 40}},
    }
    non_webhook_payload: dict[str, Any] = {
        "repository": {"full_name": "acme/non-webhook-repo"},
        "pull_request": {"base": {"sha": BASE_SHA}, "head": {"sha": "9" * 40}},
    }
    async with maker() as session, session.begin():
        session.add(
            Trigger(
                id=trigger_id,
                organisation_id=org_id,
                pipeline_id=uuid.uuid4(),
                owner_team_id=OWNER,
                name="webhook-trigger",
                stored_trigger_type="webhook",
                config_json={},
                account_id=uuid.uuid4(),
            )
        )
        session.add(
            Run(
                id=run_id,
                organisation_id=org_id,
                pipeline_id=uuid.uuid4(),
                snapshot_id=uuid.uuid4(),
                trigger_id=trigger_id,
                stored_trigger_type="webhook",
                status="running",
                run_number=1,
                owner_team_id=OWNER,
                input_hash="a" * 64,
                langgraph_thread_id=f"thread-{run_id}",
                input_payload={
                    "repository": {"full_name": "acme/mapped-input-repo"},
                    "pull_request": {"base": {"sha": BASE_SHA}, "head": {"sha": "0" * 40}},
                },
            )
        )
        accepted_event_id = uuid.uuid4()
        rejected_event_id = uuid.uuid4()
        non_webhook_event_id = uuid.uuid4()
        session.add_all(
            [
                TriggerEvent(
                    id=accepted_event_id,
                    organisation_id=org_id,
                    trigger_id=trigger_id,
                    stored_trigger_type="webhook",
                    raw_payload_hash="b" * 64,
                    received_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
                    validation_result="accepted",
                    run_id=run_id,
                ),
                TriggerEvent(
                    id=rejected_event_id,
                    organisation_id=org_id,
                    trigger_id=trigger_id,
                    stored_trigger_type="webhook",
                    raw_payload_hash="c" * 64,
                    received_at=datetime(2026, 1, 1, 13, 0, tzinfo=UTC),
                    validation_result="schema_validation_failed",
                    run_id=run_id,
                ),
                TriggerEvent(
                    id=non_webhook_event_id,
                    organisation_id=org_id,
                    trigger_id=trigger_id,
                    stored_trigger_type="manual",
                    raw_payload_hash="d" * 64,
                    received_at=datetime(2026, 1, 1, 14, 0, tzinfo=UTC),
                    validation_result="accepted",
                    run_id=run_id,
                ),
            ]
        )
        session.add_all(
            [
                WebhookPayload(
                    organisation_id=org_id,
                    trigger_event_id=accepted_event_id,
                    raw_body=b"{}",
                    raw_payload=accepted_payload,
                    expires_at=datetime(2026, 2, 1, tzinfo=UTC),
                ),
                WebhookPayload(
                    organisation_id=org_id,
                    trigger_event_id=rejected_event_id,
                    raw_body=b"{}",
                    raw_payload=rejected_payload,
                    expires_at=datetime(2026, 2, 1, tzinfo=UTC),
                ),
                WebhookPayload(
                    organisation_id=org_id,
                    trigger_event_id=non_webhook_event_id,
                    raw_body=b"{}",
                    raw_payload=non_webhook_payload,
                    expires_at=datetime(2026, 2, 1, tzinfo=UTC),
                ),
            ]
        )
        await session.flush()
    try:
        yield maker, run_id, org_id, accepted_payload
    finally:
        await engine.dispose()


async def test_check_loop_evaluates_observed_over_reported_and_records_evidence(monkeypatch: Any) -> None:
    session = _recording_session()
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    hub = _FakeHub({cid: connector})

    async def _resolver(_check_def: CheckDefDTO, output: Any) -> DiffPolicyCheckContext | None:
        return await build_diff_policy_check_context(
            output=output,
            observation_payload=_github_payload(),
            owner_team_id=OWNER,
            hub=hub,
        )

    check_def = _diff_policy_def()
    results = await run_checks_persist_before_decide(
        check_defs=[check_def],
        resolve_check_target=lambda _def: {"changed_files": ["src/a.py"]},
        resolve_model_judge=lambda _def: None,
        run_id=uuid.uuid4(),
        org_id=check_def.org_id,
        session_factory=_factory(session),
        node_id=check_def.node_id,
        resolve_changed_set=_resolver,
    )

    result = results["diff-policy-check"]
    assert result.passed is False
    assert "provenance=observed" in result.detail
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    assert len(evidence_rows) == 10
    values = _evidence_map(evidence_rows)
    assert values[f"changed_set_observed_check_{check_def.id}"] == ["infra/db.py"]
    assert values[f"changed_set_reported_check_{check_def.id}"] == ["src/a.py"]
    assert values[f"changed_set_evaluated_check_{check_def.id}"] == ["infra/db.py"]
    assert values[f"changed_set_evaluated_provenance_check_{check_def.id}"] == "observed"
    assert values[f"changed_set_drift_check_{check_def.id}"] == ["infra/db.py", "src/a.py"]
    assert values[f"changed_set_observed_commit_sha_check_{check_def.id}"] == SHA
    assert values[f"changed_set_observed_source_check_{check_def.id}"] == "vcs_connector"
    assert values[f"changed_set_observed_repo_check_{check_def.id}"] == "acme/repo"
    assert values[f"changed_set_policy_passed_check_{check_def.id}"] is False
    assert all(row.owner_team_id == OWNER for row in evidence_rows)


async def test_check_loop_falls_back_to_reported_with_reported_provenance(monkeypatch: Any) -> None:
    session = _recording_session()
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())

    async def _resolver(_check_def: CheckDefDTO, output: Any) -> DiffPolicyCheckContext | None:
        return await build_diff_policy_check_context(
            output=output,
            observation_payload=None,
            owner_team_id=OWNER,
            hub=None,
        )

    check_def = _diff_policy_def()
    results = await run_checks_persist_before_decide(
        check_defs=[check_def],
        resolve_check_target=lambda _def: {"changed_files": ["src/a.py"]},
        resolve_model_judge=lambda _def: None,
        run_id=uuid.uuid4(),
        org_id=check_def.org_id,
        session_factory=_factory(session),
        node_id=check_def.node_id,
        resolve_changed_set=_resolver,
    )

    result = results["diff-policy-check"]
    assert result.passed is True
    assert "provenance=reported" in result.detail
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    values = _evidence_map(evidence_rows)
    assert len(evidence_rows) == 10
    assert values[f"changed_set_observed_check_{check_def.id}"] is None
    assert values[f"changed_set_observed_commit_sha_check_{check_def.id}"] is None
    assert values[f"changed_set_observed_source_check_{check_def.id}"] is None
    assert values[f"changed_set_observed_repo_check_{check_def.id}"] is None
    assert values[f"changed_set_evaluated_provenance_check_{check_def.id}"] == "reported"
    assert values[f"changed_set_policy_passed_check_{check_def.id}"] is True


async def test_check_loop_fails_closed_when_no_changed_set_is_available(monkeypatch: Any) -> None:
    session = _recording_session()
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())

    async def _resolver(_check_def: CheckDefDTO, _output: Any) -> DiffPolicyCheckContext | None:
        return None

    check_def = _diff_policy_def()
    results = await run_checks_persist_before_decide(
        check_defs=[check_def],
        resolve_check_target=lambda _def: {"changed_files": ["src/a.py"]},
        resolve_model_judge=lambda _def: None,
        run_id=uuid.uuid4(),
        org_id=check_def.org_id,
        session_factory=_factory(session),
        node_id=check_def.node_id,
        resolve_changed_set=_resolver,
    )

    result = results["diff-policy-check"]
    assert result.passed is False
    assert result.outcome.value == "error"
    assert "no resolved changed set" in result.detail
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    assert not evidence_rows


async def test_check_loop_uses_the_default_resolver_when_none_is_injected(monkeypatch: Any) -> None:
    session = _recording_session()
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())
    output = {"changed_files": ["src/a.py"]}
    context = await build_diff_policy_check_context(
        output=output,
        observation_payload=None,
        owner_team_id=OWNER,
        hub=None,
    )
    assert context is not None
    resolver = AsyncMock(return_value=context)
    monkeypatch.setattr(check_persist_order, "resolve_run_diff_policy_changed_set", resolver)
    session_factory = _factory(session)
    run_id = uuid.uuid4()
    check_def = _diff_policy_def()

    results = await run_checks_persist_before_decide(
        check_defs=[check_def],
        resolve_check_target=lambda _def: output,
        resolve_model_judge=lambda _def: None,
        run_id=run_id,
        org_id=check_def.org_id,
        session_factory=session_factory,
        node_id=check_def.node_id,
    )

    assert results["diff-policy-check"].passed is True
    resolver.assert_awaited_once_with(
        output=output,
        run_id=run_id,
        org_id=check_def.org_id,
        session_factory=session_factory,
    )
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    assert _evidence_map(evidence_rows)[f"changed_set_evaluated_provenance_check_{check_def.id}"] == "reported"


async def test_check_loop_default_resolver_manual_run_persists_reported_evidence_with_owner(
    monkeypatch: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = _recording_session()
    run_id = uuid.uuid4()
    run_row = _Row(
        _github_payload(),
        OWNER,
        trigger_id=uuid.uuid4(),
        stored_trigger_type="manual",
        trigger_event_run_id=run_id,
    )
    execute_result = MagicMock()
    execute_result.first = MagicMock(return_value=run_row)
    session.execute = AsyncMock(return_value=execute_result)
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_org", AsyncMock())
    monkeypatch.setattr(diff_policy_wiring, "set_rls_execution_context", AsyncMock())
    caplog.set_level(logging.WARNING)
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    check_def = _diff_policy_def()
    try:
        results = await run_checks_persist_before_decide(
            check_defs=[check_def],
            resolve_check_target=lambda _def: {"changed_files": ["src/a.py"]},
            resolve_model_judge=lambda _def: None,
            run_id=run_id,
            org_id=check_def.org_id,
            session_factory=_factory(session),
            node_id=check_def.node_id,
        )
    finally:
        set_connector_hub(None)

    result = results["diff-policy-check"]
    assert result.passed is True
    assert "provenance=reported" in result.detail
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    values = _evidence_map(evidence_rows)
    assert len(evidence_rows) == 10
    assert values[f"changed_set_observed_check_{check_def.id}"] is None
    assert values[f"changed_set_reported_check_{check_def.id}"] == ["src/a.py"]
    assert values[f"changed_set_evaluated_check_{check_def.id}"] == ["src/a.py"]
    assert values[f"changed_set_evaluated_provenance_check_{check_def.id}"] == "reported"
    assert values[f"changed_set_policy_passed_check_{check_def.id}"] is True
    assert all(row.owner_team_id == OWNER for row in evidence_rows)
    assert any(getattr(row, "check_id", None) == check_def.id for row in session.added_rows)
    assert not connector.queries
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.run_context_missing" not in messages
    assert "check_persist_order.changed_set_evidence_skipped" not in messages


async def test_check_loop_real_db_manual_run_persists_reported_evidence_with_owner(
    seeded_manual_run_db: tuple[async_sessionmaker[AsyncSession], uuid.UUID, uuid.UUID],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from farna.db.models.evidence import Evidence
    from farna.db.rls import set_rls_execution_context, set_rls_org

    factory, run_id, org_id = seeded_manual_run_db
    caplog.set_level(logging.WARNING)
    cid = uuid.uuid4()
    connector = _FakeConnector(ConnectorResult(records=[{"path": "infra/db.py"}]))
    set_connector_hub(_FakeHub({cid: connector}))
    check_def = _diff_policy_def(org_id=org_id)
    try:
        results = await run_checks_persist_before_decide(
            check_defs=[check_def],
            resolve_check_target=lambda _def: {"changed_files": ["src/a.py"]},
            resolve_model_judge=lambda _def: None,
            run_id=run_id,
            org_id=org_id,
            session_factory=factory,
            node_id=check_def.node_id,
        )
    finally:
        set_connector_hub(None)

    result = results["diff-policy-check"]
    assert result.passed is True
    assert "provenance=reported" in result.detail
    async with factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        evidence_rows = list((await session.execute(select(Evidence).where(Evidence.subject_id == str(run_id)))).scalars().all())
    values = _evidence_map(evidence_rows)
    assert len(evidence_rows) == 10
    assert values[f"changed_set_observed_check_{check_def.id}"] is None
    assert values[f"changed_set_reported_check_{check_def.id}"] == ["src/a.py"]
    assert values[f"changed_set_evaluated_check_{check_def.id}"] == ["src/a.py"]
    assert values[f"changed_set_evaluated_provenance_check_{check_def.id}"] == "reported"
    assert values[f"changed_set_policy_passed_check_{check_def.id}"] is True
    assert all(row.owner_team_id == OWNER for row in evidence_rows)
    assert not connector.queries
    messages = [record.getMessage() for record in caplog.records]
    assert "diff_policy.run_context_missing" not in messages
    assert "check_persist_order.changed_set_evidence_skipped" not in messages


async def test_check_loop_scopes_changed_set_evidence_per_check_and_node(monkeypatch: Any) -> None:
    session = _recording_session()
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())

    async def _resolver(_check_def: CheckDefDTO, output: Any) -> DiffPolicyCheckContext | None:
        return await build_diff_policy_check_context(
            output=output,
            observation_payload=None,
            owner_team_id=OWNER,
            hub=None,
        )

    first = _diff_policy_def(name="diff-policy-first", node_id=str(uuid.uuid4()))
    second = _diff_policy_def(name="diff-policy-second", node_id=str(uuid.uuid4()))
    run_id = uuid.uuid4()
    results = await run_checks_persist_before_decide(
        check_defs=[first, second],
        resolve_check_target=lambda check_def: {"changed_files": [f"{check_def.name}.py"]},
        resolve_model_judge=lambda _def: None,
        run_id=run_id,
        org_id=first.org_id,
        session_factory=_factory(session),
        node_id=first.node_id,
        resolve_changed_set=_resolver,
    )

    assert set(results) == {"diff-policy-first", "diff-policy-second"}
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    assert len(evidence_rows) == 20
    values = _evidence_map(evidence_rows)
    assert values[f"changed_set_reported_check_{first.id}"] == ["diff-policy-first.py"]
    assert values[f"changed_set_reported_check_{second.id}"] == ["diff-policy-second.py"]
    assert values[f"changed_set_evaluated_check_{first.id}"] == ["diff-policy-first.py"]
    assert values[f"changed_set_evaluated_check_{second.id}"] == ["diff-policy-second.py"]


async def test_check_loop_skips_changed_set_evidence_when_owner_context_is_unknown(monkeypatch: Any) -> None:
    session = _recording_session()
    monkeypatch.setattr(check_persist_order, "set_rls_org", AsyncMock())
    monkeypatch.setattr(check_persist_order, "set_rls_execution_context", AsyncMock())
    output = {"changed_files": ["src/a.py"]}
    context = await build_diff_policy_check_context(
        output=output,
        observation_payload=None,
        owner_team_id=None,
        hub=None,
        skip_evidence=True,
    )
    assert context is not None
    check_def = _diff_policy_def()

    results = await run_checks_persist_before_decide(
        check_defs=[check_def],
        resolve_check_target=lambda _def: output,
        resolve_model_judge=lambda _def: None,
        run_id=uuid.uuid4(),
        org_id=check_def.org_id,
        session_factory=_factory(session),
        node_id=check_def.node_id,
        resolve_changed_set=AsyncMock(return_value=context),
    )

    assert results["diff-policy-check"].passed is True
    evidence_rows = [row for row in session.added_rows if str(getattr(row, "key", "")).startswith("changed_set_")]
    assert not evidence_rows
    assert any(getattr(row, "check_id", None) == check_def.id for row in session.added_rows)
