"""Unit tests for the shared run trace-reference contract (FAR-3763)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace, TracebackType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import farna.core.trace_refs as trace_refs_module
from farna.core.agent_event_evidence import parse_session_id
from farna.core.cost_controller.finalize import finalize_cost
from farna.core.trace_refs import (
    TRACE_STATUS_LADDER,
    LangfuseTarget,
    build_instance_tag,
    build_tags,
    build_trace_link,
    derive_trace_status,
    load_trace_refs,
    parse_attempt_number,
    record_run_trace_refs,
    record_trace_ref,
    resolve_langfuse_target,
    resolve_langfuse_target_for_org,
    trace_ref_contract,
    trace_ref_provenance,
)
from farna.db.crud.run_node_outputs import RunBlobs
from farna.db.models.run_trace_ref import (
    TRACE_STATUS_ABSENT,
    TRACE_STATUS_CONFIGURED,
    TRACE_STATUS_SESSION_SEEN,
    TRACE_STATUS_UNVERIFIABLE,
    RunTraceRef,
)

_RUN_ID = uuid.UUID("00000000-0000-0000-0000-000000000101")
_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000102")
_SESSION_ID = "ses_abc123DEF"


class _FakeNested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False


class _FakeResult:
    def __init__(self, existing: RunTraceRef | None) -> None:
        self._existing = existing

    def scalar_one_or_none(self) -> RunTraceRef | None:
        return self._existing


class _FakeSession:
    def __init__(self, *, existing: RunTraceRef | None = None, fail: bool = False) -> None:
        self.existing = existing
        self.fail = fail
        self.added: list[Any] = []

    def begin_nested(self) -> _FakeNested:
        if self.fail:
            raise RuntimeError("db unavailable")
        return _FakeNested()

    async def execute(self, statement: Any) -> _FakeResult:
        if self.fail:
            raise RuntimeError("db unavailable")
        return _FakeResult(self.existing)

    def add(self, obj: Any) -> None:
        self.added.append(obj)


class TestStatusLadder:
    def test_ladder_carries_the_full_vocabulary_in_order(self) -> None:
        assert TRACE_STATUS_LADDER == (
            "configured",
            "session_seen",
            "confirmed",
            "pending",
            "stale",
            "absent",
            "unverifiable",
        )

    def test_session_with_configured_target_is_session_seen(self) -> None:
        status = derive_trace_status(
            session_id=_SESSION_ID,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
        )

        assert status == TRACE_STATUS_SESSION_SEEN

    def test_session_without_target_is_unverifiable(self) -> None:
        status = derive_trace_status(session_id=_SESSION_ID, host=None, project_id=None)

        assert status == TRACE_STATUS_UNVERIFIABLE

    def test_configured_target_without_session_is_configured(self) -> None:
        status = derive_trace_status(
            session_id=None,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
        )

        assert status == TRACE_STATUS_CONFIGURED

    def test_no_session_and_no_target_is_absent(self) -> None:
        status = derive_trace_status(session_id=None, host=None, project_id=None)

        assert status == TRACE_STATUS_ABSENT


class TestLinkBuilder:
    def test_builds_a_session_link_for_https_host(self) -> None:
        link, kind = build_trace_link(
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            session_id=_SESSION_ID,
        )

        assert link == f"https://cloud.langfuse.com/project/proj-1/sessions/{_SESSION_ID}"
        assert kind == "session"

    def test_http_host_is_allowed_and_trailing_slash_is_trimmed(self) -> None:
        link, kind = build_trace_link(
            host="http://langfuse.internal:3000/",
            project_id="p 1",
            session_id="ses/a",
        )

        assert kind == "session"
        assert link == "http://langfuse.internal:3000/project/p%201/sessions/ses%2Fa"

    @pytest.mark.parametrize(
        "host",
        [
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "ftp://langfuse.example",
            "https://user:pass@langfuse.example",
            "https://langfuse.example/?next=evil",
            "https://langfuse.example/#frag",
            "",
        ],
    )
    def test_unsafe_or_invalid_host_yields_no_link(self, host: str) -> None:
        result = build_trace_link(host=host, project_id="proj-1", session_id=_SESSION_ID)

        assert result == (None, None)

    @pytest.mark.parametrize(
        ("project_id", "session_id"),
        [
            (None, _SESSION_ID),
            ("proj-1", None),
            ("", _SESSION_ID),
            ("proj-1", "   "),
        ],
    )
    def test_missing_project_or_session_yields_no_link(self, project_id: str | None, session_id: str | None) -> None:
        result = build_trace_link(host="https://cloud.langfuse.com", project_id=project_id, session_id=session_id)

        assert result == (None, None)


class TestTagsAndProvenance:
    def test_tags_use_the_exact_ticket_format(self) -> None:
        run_tag, node_tag, attempt_tag = build_tags(run_id=_RUN_ID, node_id="node-a", attempt=2)

        assert run_tag == f"farna:run_id={_RUN_ID}"
        assert node_tag == "farna:node_id=node-a"
        assert attempt_tag == "farna:attempt=2"

    def test_provenance_keeps_each_fact_separate(self) -> None:
        provenance = trace_ref_provenance()

        assert provenance == {"trace": "reported", "session_id": "observed", "tags": "derived"}

    def test_attempt_number_reads_numeric_suffix(self) -> None:
        assert parse_attempt_number(f"run:{_RUN_ID}:node:node-a:3") == 3

    def test_attempt_number_falls_back_to_one_for_non_numeric_suffix(self) -> None:
        assert parse_attempt_number(f"run:{_RUN_ID}:node:node-a:deadbeef") == 1

    def test_build_tags_without_instance_keeps_the_three_base_tags(self) -> None:
        assert build_tags(run_id=_RUN_ID, node_id="node-a", attempt=2) == (
            f"farna:run_id={_RUN_ID}",
            "farna:node_id=node-a",
            "farna:attempt=2",
        )

    def test_build_tags_appends_a_normalised_instance_tag(self) -> None:
        tags = build_tags(run_id=_RUN_ID, node_id="node-a", attempt=2, instance="  Acme_Org-1.v2:prod  ")

        assert tags == (
            f"farna:run_id={_RUN_ID}",
            "farna:node_id=node-a",
            "farna:attempt=2",
            "farna:instance=Acme_Org-1.v2:prod",
        )

    @pytest.mark.parametrize(
        "slug",
        [None, "", "   ", "bad\x00slug", "bad\nslug", "has space", "bad/slash", "caf\u00e9", 123],
        ids=["none", "empty", "blank", "nul", "newline", "space", "slash", "non_ascii", "non_str"],
    )
    def test_build_instance_tag_omits_unusable_slugs(self, slug: Any) -> None:
        assert build_instance_tag(slug) is None
        assert len(build_tags(run_id=_RUN_ID, node_id="node-a", attempt=2, instance=slug)) == 3

    def test_build_instance_tag_truncates_to_the_langfuse_tag_limit(self) -> None:
        tag = build_instance_tag("a" * 300)

        assert tag == "farna:instance=" + ("a" * 185)
        assert tag is not None
        assert len(tag) == 200

    def test_attempt_claim_number_is_shared_by_the_attempt_tag(self) -> None:
        attempt_key = f"run:{_RUN_ID}:node:node-a:4"

        assert parse_attempt_number(attempt_key) == 4
        assert build_tags(run_id=_RUN_ID, node_id="node-a", attempt=parse_attempt_number(attempt_key))[2] == "farna:attempt=4"


class TestSessionIdParse:
    def test_parses_top_level_session_id_from_jsonl_stream(self) -> None:
        raw = "\n".join(
            [
                '{"type":"step_start","sessionID":"ses_first","timestamp":1}',
                '{"type":"error","timestamp":2,"sessionID":"ses_second","error":{"name":"APIError"}}',
            ],
        )

        assert parse_session_id(raw) == "ses_first"

    def test_parses_error_envelope_shape(self) -> None:
        raw = '{"type":"error","timestamp":1792383277602,"sessionID":"ses_eada2b619ffenTLnex5fpoWdbU","error":{"name":"APIError"}}'

        assert parse_session_id(raw) == "ses_eada2b619ffenTLnex5fpoWdbU"

    def test_skips_malformed_and_unusable_lines(self) -> None:
        raw = "\n".join(
            [
                "not json",
                '["sessionID"]',
                '{"type":"error","sessionID":123}',
                '{"type":"error","sessionID":""}',
                '{"type":"text","part":{"text":"no session"}}',
                '{"type":"error","sessionID":"ses_good"}',
            ],
        )

        assert parse_session_id(raw) == "ses_good"

    def test_missing_or_none_stream_yields_none(self) -> None:
        assert parse_session_id(None) is None
        assert parse_session_id("") is None
        assert parse_session_id("no events here") is None

    def test_overlong_or_control_session_id_is_rejected(self) -> None:
        long_line = '{"sessionID":"' + "x" * 300 + '"}'
        control_line = '{"sessionID":"ses_bad\\u0007"}'

        assert parse_session_id(long_line) is None
        assert parse_session_id(control_line) is None

    def test_deeply_nested_line_does_not_break_a_valid_sibling(self) -> None:
        raw = "[" * 20_000 + '"sessionID"' + "]" * 20_000 + '\n{"sessionID":"ses_ok"}'

        assert parse_session_id(raw) == "ses_ok"


class TestRecordTraceRef:
    async def test_record_writes_derived_contract_fields(self) -> None:
        session = _FakeSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=2,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            session_id=_SESSION_ID,
        )

        assert written is True
        assert len(session.added) == 1
        row = session.added[0]
        assert row.run_tag == f"farna:run_id={_RUN_ID}"
        assert row.node_tag == "farna:node_id=node-a"
        assert row.attempt_tag == "farna:attempt=2"
        assert row.session_id == _SESSION_ID
        assert row.link == f"https://cloud.langfuse.com/project/proj-1/sessions/{_SESSION_ID}"
        assert row.link_kind == "session"
        assert row.status == TRACE_STATUS_SESSION_SEEN
        assert row.provenance == {"trace": "reported", "session_id": "observed", "tags": "derived"}

    async def test_record_keeps_the_three_stored_tag_columns_without_instance(self) -> None:
        session = _FakeSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=2,
        )

        assert written is True
        row = session.added[0]
        assert (row.run_tag, row.node_tag, row.attempt_tag) == (
            f"farna:run_id={_RUN_ID}",
            "farna:node_id=node-a",
            "farna:attempt=2",
        )
        assert "instance_tag" not in trace_ref_contract(row)

    async def test_write_failure_is_fail_open_and_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        session = _FakeSession(fail=True)
        caplog.set_level("WARNING", logger="farna.core.trace_refs")

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            session_id=_SESSION_ID,
        )

        assert written is False
        assert "trace_refs.write_failed" in caplog.text

    async def test_unknown_status_is_rejected_without_raising(self) -> None:
        session = _FakeSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            status="verified",
        )

        assert written is False
        assert not session.added

    async def test_record_run_trace_refs_reads_telemetry_and_markers_fail_open(self) -> None:
        session = _FakeSession()
        telemetry = {
            "node-a": {
                "attempt_key": f"run:{_RUN_ID}:node:node-a:2",
                "agent_stdout": '{"type":"step_start","sessionID":"ses_from_telemetry"}',
            },
        }
        markers = {
            f"run:{_RUN_ID}:node:node-b:1": {
                "node_id": "node-b",
                "attempt_key": f"run:{_RUN_ID}:node:node-b:1",
                "raw_output": '{"type":"error","sessionID":"ses_from_marker"}',
            },
        }

        written = await record_run_trace_refs(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            telemetry=telemetry,
            markers=markers,
            target=LangfuseTarget(host="https://cloud.langfuse.com", project_id="proj-1"),
        )

        assert written == 2
        by_node = {row.node_id: row for row in session.added}
        assert by_node["node-a"].session_id == "ses_from_telemetry"
        assert by_node["node-a"].attempt == 2
        assert by_node["node-b"].session_id == "ses_from_marker"
        assert by_node["node-b"].attempt == 1

    async def test_record_run_trace_refs_skips_unconfigured_runs_without_a_session(self) -> None:
        session = _FakeSession()
        telemetry = {"node-a": {"attempt_key": "run:x:node:node-a:1", "agent_stdout": "plain output"}}

        written = await record_run_trace_refs(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            telemetry=telemetry,
            markers=None,
            target=LangfuseTarget(host=None, project_id=None),
        )

        assert written == 0
        assert not session.added

    async def test_record_run_trace_refs_survives_a_write_failure(self) -> None:
        session = _FakeSession(fail=True)
        telemetry = {"node-a": {"attempt_key": "run:x:node:node-a:1", "agent_stdout": '{"sessionID":"ses_x"}'}}

        written = await record_run_trace_refs(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            telemetry=telemetry,
            markers=None,
            target=LangfuseTarget(host="https://cloud.langfuse.com", project_id="proj-1"),
        )

        assert written == 0


class TestTargetResolution:
    def test_resolves_normalised_env_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com/")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", " proj-1 ")

        target = resolve_langfuse_target()

        assert target.host == "https://cloud.langfuse.com"
        assert target.project_id == "proj-1"
        assert target.configured is True

    def test_invalid_host_resolves_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "javascript:alert(1)")
        monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)

        target = resolve_langfuse_target()

        assert target.host is None
        assert target.project_id is None

    async def test_org_agent_trace_setting_is_the_source_over_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "env-proj")
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "langfuse",
                "host": "https://org.langfuse.test/",
                "project_id": "org-proj",
            }
        }
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host == "https://org.langfuse.test"
        assert target.project_id == "org-proj"

    async def test_disabled_org_agent_trace_ignores_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "env-proj")
        config = {
            "agent_trace": {
                "enabled": False,
                "provider": "langfuse",
                "host": "https://org.langfuse.test",
                "project_id": "org-proj",
            }
        }
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host is None
        assert target.project_id is None

    async def test_env_fallback_only_when_no_agent_trace_block_stored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "env-proj")
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value={"otlp_endpoint": "http://x"})):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host == "https://env.langfuse.test"
        assert target.project_id == "env-proj"

    async def test_org_unsupported_provider_yields_no_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "other",
                "host": "https://org.langfuse.test",
                "project_id": "org-proj",
            }
        }
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host is None
        assert target.project_id is None

    async def test_org_non_dict_agent_trace_yields_no_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        config = {"agent_trace": "corrupt"}
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host is None
        assert target.project_id is None

    async def test_non_dict_otel_config_falls_back_to_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "env-proj")
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value="not-a-dict")):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host == "https://env.langfuse.test"
        assert target.project_id == "env-proj"


class TestOrgTargetResolution:
    async def test_settings_read_failure_falls_back_to_env_and_logs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "env-proj")
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(side_effect=RuntimeError("db down"))):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host == "https://env.langfuse.test"
        assert target.project_id == "env-proj"
        assert "trace_refs.org_settings_read_failed" in caplog.text

    async def test_settings_read_cancellation_propagates(self) -> None:
        with (
            patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(side_effect=asyncio.CancelledError)),
            pytest.raises(asyncio.CancelledError),
        ):
            await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

    async def test_non_dict_org_settings_yield_unconfigured_target(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("LANGFUSE_HOST", raising=False)
        monkeypatch.delenv("LANGFUSE_PROJECT_ID", raising=False)
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=["not", "a", "dict"])):
            target = await resolve_langfuse_target_for_org(_FakeSession(), _ORG_ID)

        assert target.host is None
        assert target.project_id is None


class TestContractSerialization:
    def test_contract_includes_shared_keys_and_iso_confirmed_at(self) -> None:
        row = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            run_tag=f"farna:run_id={_RUN_ID}",
            node_tag="farna:node_id=node-a",
            attempt_tag="farna:attempt=1",
            session_id=_SESSION_ID,
            link="https://cloud.langfuse.com/project/proj-1/sessions/ses_abc123DEF",
            link_kind="session",
            status="confirmed",
            provenance={"trace": "reported"},
            confirmed_at=None,
        )

        contract = trace_ref_contract(row)

        for key in (
            "host",
            "project_id",
            "run_tag",
            "node_tag",
            "attempt_tag",
            "session_id",
            "link",
            "link_kind",
            "status",
            "provenance",
            "confirmed_at",
        ):
            assert key in contract
        assert contract["confirmed_at"] is None
        assert contract["status"] == "confirmed"


class TestTraceRefBranchCoverage:
    def test_control_character_component_is_rejected(self) -> None:
        link, kind = build_trace_link(host="https://cloud.langfuse.com", project_id="proj-1", session_id="ses\nbad")

        assert link is None
        assert kind is None

    def test_contract_serialises_confirmed_at_timestamp(self) -> None:
        confirmed_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        row = SimpleNamespace(
            provider="langfuse",
            node_id="node-a",
            attempt=1,
            host=None,
            project_id=None,
            run_tag="farna:run_id=r",
            node_tag="farna:node_id=node-a",
            attempt_tag="farna:attempt=1",
            session_id=None,
            link=None,
            link_kind=None,
            status="confirmed",
            provenance={"trace": "reported"},
            confirmed_at=confirmed_at,
        )

        contract = trace_ref_contract(row)  # type: ignore[arg-type]

        assert contract["confirmed_at"] == confirmed_at.isoformat()


class TestRecordTraceRefBranches:
    async def test_blank_node_id_is_rejected_without_writing(self) -> None:
        session = _FakeSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="   ",
            attempt=1,
        )

        assert written is False
        assert not session.added

    async def test_overlong_node_tag_is_rejected_without_writing(self) -> None:
        session = _FakeSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="n" * 512,
            attempt=1,
        )

        assert written is False
        assert not session.added

    async def test_update_refreshes_an_existing_row(self) -> None:
        confirmed_at = datetime(2026, 1, 1, tzinfo=UTC)
        existing = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host=None,
            project_id=None,
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id=None,
            link=None,
            link_kind=None,
            status=TRACE_STATUS_ABSENT,
            provenance={},
            confirmed_at=None,
        )
        session = _FakeSession(existing=existing)

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            session_id=_SESSION_ID,
            confirmed_at=confirmed_at,
        )

        assert written is True
        assert existing.session_id == _SESSION_ID
        assert existing.status == TRACE_STATUS_SESSION_SEEN
        assert existing.confirmed_at == confirmed_at
        assert existing.link_kind == "session"

    async def test_confirmed_row_is_preserved_on_idempotent_rerecord(self) -> None:
        confirmed_at = datetime(2026, 1, 1, tzinfo=UTC)
        existing = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id=_SESSION_ID,
            link="https://cloud.langfuse.com/project/proj-1/sessions/ses_abc123DEF",
            link_kind="session",
            status="confirmed",
            provenance={},
            confirmed_at=confirmed_at,
        )
        session = _FakeSession(existing=existing)

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            session_id=_SESSION_ID,
        )

        assert written is True
        assert existing.status == "confirmed"
        assert existing.confirmed_at == confirmed_at

    async def test_explicit_confirmed_status_sets_or_keeps_timestamp(self) -> None:
        confirmed_at = datetime(2026, 1, 1, tzinfo=UTC)
        first = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host=None,
            project_id=None,
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id=_SESSION_ID,
            link=None,
            link_kind=None,
            status="session_seen",
            provenance={},
            confirmed_at=None,
        )
        second = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-b",
            attempt=1,
            provider="langfuse",
            host=None,
            project_id=None,
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id=_SESSION_ID,
            link=None,
            link_kind=None,
            status="confirmed",
            provenance={},
            confirmed_at=confirmed_at,
        )

        first_written = await record_trace_ref(
            _FakeSession(existing=first),  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            session_id=_SESSION_ID,
            status="confirmed",
            confirmed_at=confirmed_at,
        )
        second_written = await record_trace_ref(
            _FakeSession(existing=second),  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-b",
            attempt=1,
            session_id=_SESSION_ID,
            status="confirmed",
            confirmed_at=None,
        )

        assert first_written is True
        assert first.confirmed_at == confirmed_at
        assert first.status == "confirmed"
        assert second_written is True
        assert second.confirmed_at == confirmed_at

    async def test_cancellation_in_write_propagates(self) -> None:
        class _CancelSession:
            def begin_nested(self) -> None:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await record_trace_ref(
                _CancelSession(),  # type: ignore[arg-type]
                organisation_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id="node-a",
                attempt=1,
            )

    async def test_conflict_retries_as_update(self) -> None:
        from sqlalchemy.exc import IntegrityError

        confirmed_at = datetime(2026, 1, 1, tzinfo=UTC)
        existing = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id=_SESSION_ID,
            link=f"https://cloud.langfuse.com/project/proj-1/sessions/{_SESSION_ID}",
            link_kind="session",
            status="pending",
            provenance={},
            confirmed_at=None,
        )

        class _ConflictSession(_FakeSession):
            def __init__(self) -> None:
                super().__init__(existing=existing)
                self.calls = 0

            async def execute(self, statement: Any) -> _FakeResult:
                self.calls += 1
                if self.calls == 1:
                    raise IntegrityError("insert", {}, Exception("duplicate key"))
                return _FakeResult(self.existing)

        session = _ConflictSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            session_id=_SESSION_ID,
            status="confirmed",
            confirmed_at=confirmed_at,
        )

        assert written is True
        assert session.calls == 2
        assert existing.status == "confirmed"
        assert existing.confirmed_at == confirmed_at

    async def test_conflict_with_unresolved_row_returns_false(self) -> None:
        from sqlalchemy.exc import IntegrityError

        class _ConflictSession(_FakeSession):
            async def execute(self, statement: Any) -> _FakeResult:
                raise IntegrityError("insert", {}, Exception("duplicate key"))

        session = _ConflictSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
        )

        assert written is False

    async def test_conflict_retry_error_returns_false(self) -> None:
        from sqlalchemy.exc import IntegrityError

        class _ConflictSession(_FakeSession):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            async def execute(self, statement: Any) -> _FakeResult:
                self.calls += 1
                if self.calls == 1:
                    raise IntegrityError("insert", {}, Exception("duplicate key"))
                raise RuntimeError("still broken")

        session = _ConflictSession()

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
        )

        assert written is False

    async def test_conflict_retry_cancellation_propagates(self) -> None:
        from sqlalchemy.exc import IntegrityError

        class _ConflictSession(_FakeSession):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            async def execute(self, statement: Any) -> _FakeResult:
                self.calls += 1
                if self.calls == 1:
                    raise IntegrityError("insert", {}, Exception("duplicate key"))
                raise asyncio.CancelledError

        session = _ConflictSession()

        with pytest.raises(asyncio.CancelledError):
            await record_trace_ref(
                session,  # type: ignore[arg-type]
                organisation_id=_ORG_ID,
                run_id=_RUN_ID,
                node_id="node-a",
                attempt=1,
            )

    async def test_collect_observations_skips_invalid_entries(self) -> None:
        session = _FakeSession()
        telemetry = {
            "not-dict-node": "ignored",
            "   ": {"attempt_key": "run:x:node:blank:1", "agent_stdout": '{"sessionID":"ses_blank"}'},
            "node-a": {"attempt_key": "run:x:node:node-a:1", "agent_stdout": '{"sessionID":"ses_a"}'},
        }
        markers = {
            "not-dict-marker": "ignored",
            "marker-empty-node": {"node_id": "   ", "attempt_key": "run:x:node:empty:1", "raw_output": "{}"},
            "marker-fallback": {"node_id": "node-c", "raw_output": '{"sessionID":"ses_c"}'},
            123: {"node_id": "node-d", "raw_output": '{"sessionID":"ses_d"}'},
            "marker-b": {
                "node_id": "node-b",
                "attempt_key": "run:x:node:node-b:1",
                "raw_output": '{"sessionID":"ses_b"}',
            },
        }

        written = await record_run_trace_refs(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            telemetry=telemetry,
            markers=markers,
            target=LangfuseTarget(host="https://cloud.langfuse.com", project_id="proj-1"),
        )

        assert written == 4
        assert {row.node_id for row in session.added} == {"node-a", "node-b", "node-c", "node-d"}

    async def test_record_run_trace_refs_uses_org_destination_when_target_omitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_HOST", "https://env.langfuse.test")
        monkeypatch.setenv("LANGFUSE_PROJECT_ID", "env-proj")
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "langfuse",
                "host": "https://org.langfuse.test",
                "project_id": "org-proj",
            }
        }
        session = _FakeSession()
        with patch("farna.db.crud.observability.get_otel_config", new=AsyncMock(return_value=config)):
            written = await record_run_trace_refs(
                session,  # type: ignore[arg-type]
                organisation_id=_ORG_ID,
                run_id=_RUN_ID,
                telemetry={"node-a": {"attempt_key": f"run:{_RUN_ID}:node:node-a:1", "agent_stdout": '{"sessionID":"ses_org"}'}},
                markers=None,
            )
        assert written == 1
        row = session.added[0]
        assert row.host == "https://org.langfuse.test"
        assert row.project_id == "org-proj"
        assert row.link == "https://org.langfuse.test/project/org-proj/sessions/ses_org"

    async def test_record_run_swallows_unexpected_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom() -> LangfuseTarget:
            raise RuntimeError("boom")

        monkeypatch.setattr(trace_refs_module, "resolve_langfuse_target", _boom)

        written = await record_run_trace_refs(
            _FakeSession(),  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            telemetry={"node-a": {"agent_stdout": '{"sessionID":"ses_a"}'}},
            markers=None,
        )

        assert written == 0

    async def test_record_run_cancellation_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _cancel() -> LangfuseTarget:
            raise asyncio.CancelledError

        monkeypatch.setattr(trace_refs_module, "resolve_langfuse_target", _cancel)

        with pytest.raises(asyncio.CancelledError):
            await record_run_trace_refs(
                _FakeSession(),  # type: ignore[arg-type]
                organisation_id=_ORG_ID,
                run_id=_RUN_ID,
                telemetry={"node-a": {"agent_stdout": '{"sessionID":"ses_a"}'}},
                markers=None,
            )

    async def test_load_returns_rows_from_real_result_shape(self) -> None:
        row = self._row_for_load()

        class _Scalars:
            def all(self) -> list[RunTraceRef]:
                return [row]

        class _Result:
            def scalars(self) -> _Scalars:
                return _Scalars()

        class _Session:
            async def execute(self, statement: Any) -> _Result:
                return _Result()

        loaded = await load_trace_refs(_Session(), run_id=_RUN_ID, organisation_id=_ORG_ID)  # type: ignore[arg-type]

        assert loaded == [row]

    @staticmethod
    def _row_for_load() -> RunTraceRef:
        return RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host=None,
            project_id=None,
            run_tag="r",
            node_tag="n",
            attempt_tag="a",
            session_id=None,
            link=None,
            link_kind=None,
            status="absent",
            provenance={},
            confirmed_at=None,
        )


class TestRouteTraceRefsDegradation:
    async def test_cancellation_in_route_loader_propagates(self) -> None:
        from farna.api.routes.runs import _do_get_trace_refs

        class _CancelFactory:
            def __call__(self) -> _CancelFactory:
                return self

            async def __aenter__(self) -> Any:
                raise asyncio.CancelledError

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                tb: TracebackType | None,
            ) -> bool:
                return False

        principal = SimpleNamespace(organisation_id=_ORG_ID)

        with pytest.raises(asyncio.CancelledError):
            await _do_get_trace_refs(_CancelFactory(), principal, _RUN_ID)  # type: ignore[arg-type]


class TestTraceRefWiring:
    async def test_rerecord_keeps_richer_non_terminal_status(self) -> None:
        existing = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id=_SESSION_ID,
            link=f"https://cloud.langfuse.com/project/proj-1/sessions/{_SESSION_ID}",
            link_kind="session",
            status="pending",
            provenance={},
            confirmed_at=None,
        )
        session = _FakeSession(existing=existing)

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
        )

        assert written is True
        assert existing.status == "pending"

    async def test_record_run_skips_non_dict_telemetry_but_reads_markers(self) -> None:
        session = _FakeSession()

        written = await record_run_trace_refs(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            telemetry="not-a-dict",  # type: ignore[arg-type]
            markers={
                "m": {
                    "node_id": "node-b",
                    "attempt_key": "run:x:node:node-b:1",
                    "raw_output": '{"sessionID":"ses_b"}',
                },
            },
            target=LangfuseTarget(host="https://cloud.langfuse.com", project_id="proj-1"),
        )

        assert written == 1
        assert session.added[0].node_id == "node-b"

    async def test_rerecord_preserves_snapshotted_target_link_and_richer_status(self) -> None:
        confirmed_at = datetime(2026, 1, 1, tzinfo=UTC)
        existing = RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host="https://old.langfuse.test",
            project_id="old-proj",
            run_tag="old",
            node_tag="old",
            attempt_tag="old",
            session_id="ses_old",
            link="https://old.langfuse.test/project/old-proj/sessions/ses_old",
            link_kind="session",
            status="confirmed",
            provenance={},
            confirmed_at=confirmed_at,
        )
        session = _FakeSession(existing=existing)

        written = await record_trace_ref(
            session,  # type: ignore[arg-type]
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            host="https://new.langfuse.test",
            project_id="new-proj",
            session_id="ses_new",
        )

        assert written is True
        assert existing.host == "https://old.langfuse.test"
        assert existing.project_id == "old-proj"
        assert existing.session_id == "ses_old"
        assert existing.link == "https://old.langfuse.test/project/old-proj/sessions/ses_old"
        assert existing.link_kind == "session"
        assert existing.status == "confirmed"
        assert existing.confirmed_at == confirmed_at

    async def test_finalize_cost_records_trace_refs_from_outputs_and_markers(self) -> None:
        from tests.unit.api.mock_session import configure_mock_session

        run = MagicMock()
        run.id = uuid.uuid4()
        run.organisation_id = _ORG_ID
        run.owner_team_id = None
        run.node_token_usage = None
        run.outputs_json = None
        run.node_telemetry_json = None
        run.started_at = None
        run.snapshot_id = uuid.uuid4()
        run.ledger_written = False
        run.ledger_refused_at = None
        run.status = "complete"
        session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
        session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run)))
        blobs = RunBlobs(
            outputs={"node-a": {"ok": True}},
            telemetry={"node-a": {"attempt_key": "run:x:node:node-a:1", "agent_stdout": '{"sessionID":"ses_fin"}'}},
            markers={"m": {"node_id": "node-b", "attempt_key": "run:x:node:node-b:1", "raw_output": '{"sessionID":"ses_b"}'}},
        )
        recorded = AsyncMock(return_value=2)
        with (
            patch("farna.core.cost_controller.finalize.update_run_status"),
            patch("farna.core.cost_controller.finalize.read_run_blobs", AsyncMock(return_value=blobs)),
            patch("farna.core.cost_controller.finalize.record_run_trace_refs", recorded),
        ):
            await finalize_cost(
                session,
                run_id=run.id,
                org_id=_ORG_ID,
                status="complete",
                segment_node_token_usage=None,
                segment_completed_node_outputs=None,
                node_type_map={},
                is_terminal=True,
            )

        recorded.assert_awaited_once()
        kwargs = recorded.await_args.kwargs
        assert kwargs["run_id"] == run.id
        assert kwargs["organisation_id"] == _ORG_ID
        assert kwargs["telemetry"] == blobs.telemetry
        assert kwargs["markers"] == blobs.markers


class TestDerivedDeadlineTraceRefWiring:
    async def test_finalize_failed_run_marker_branch_records_trace_refs(self) -> None:
        import farna.core.cost_controller.finalize as finalize_module

        run = MagicMock()
        run.id = uuid.uuid4()
        run.organisation_id = _ORG_ID
        run.snapshot_id = uuid.uuid4()
        run.node_token_usage = None
        run.outputs_json = None
        run.node_telemetry_json = None
        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run)))
        blobs = RunBlobs(
            outputs={},
            telemetry={},
            markers={
                "m": {
                    "node_id": "node-a",
                    "attempt_key": "run:x:node:node-a:1",
                    "raw_output": '{"type":"error","sessionID":"ses_derived"}',
                },
            },
        )
        recorded = AsyncMock(return_value=1)
        with (
            patch.object(finalize_module, "read_run_blobs", AsyncMock(return_value=blobs)),
            patch.object(finalize_module, "record_run_trace_refs", recorded),
            patch.object(finalize_module, "_write_derived_deadline_terminal", AsyncMock()),
        ):
            await finalize_module._finalize_failed_run(
                session,
                run_id=run.id,
                org_id=_ORG_ID,
                error_code="node.deadline_exceeded",
                error_detail="deadline",
                derived_sandbox_wall_hours=1.0,
                derived_from="node_deadline",
            )

        recorded.assert_awaited_once()
        kwargs = recorded.await_args.kwargs
        assert kwargs["run_id"] == run.id
        assert kwargs["organisation_id"] == _ORG_ID
        assert kwargs["telemetry"] == blobs.telemetry
        assert kwargs["markers"] == blobs.markers

    async def test_salvage_cancelled_run_cost_records_trace_refs(self) -> None:
        import farna.core.cost_controller.finalize as finalize_module

        run = MagicMock()
        run.id = uuid.uuid4()
        run.organisation_id = _ORG_ID
        run.status = "cancelled"
        run.total_cost_usd = None
        run.cost_breakdown = None
        session = MagicMock()
        session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run)))
        blobs = RunBlobs(
            outputs={},
            telemetry={},
            markers={
                "m": {
                    "node_id": "node-a",
                    "attempt_key": "run:x:node:node-a:1",
                    "raw_output": '{"type":"error","sessionID":"ses_salvage"}',
                },
            },
        )
        recorded = AsyncMock(return_value=1)
        with (
            patch.object(finalize_module, "set_mutation_row_lock_timeout", AsyncMock()),
            patch.object(finalize_module, "read_run_blobs", AsyncMock(return_value=blobs)),
            patch.object(finalize_module, "record_run_trace_refs", recorded),
        ):
            await finalize_module.salvage_cancelled_run_cost(
                session,
                run_id=run.id,
                org_id=_ORG_ID,
            )

        recorded.assert_awaited_once()
        kwargs = recorded.await_args.kwargs
        assert kwargs["run_id"] == run.id
        assert kwargs["organisation_id"] == _ORG_ID
        assert kwargs["telemetry"] == blobs.telemetry
        assert kwargs["markers"] == blobs.markers


class TestRouteTraceRefHelpers:
    class _Nested:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool:
            return False

    class _Session:
        def begin(self) -> TestRouteTraceRefHelpers._Nested:
            return TestRouteTraceRefHelpers._Nested()

    class _Factory:
        def __call__(self) -> TestRouteTraceRefHelpers._Factory:
            return self

        async def __aenter__(self) -> TestRouteTraceRefHelpers._Session:
            return TestRouteTraceRefHelpers._Session()

        async def __aexit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool:
            return False

    @staticmethod
    def _row() -> RunTraceRef:
        return RunTraceRef(
            id=uuid.uuid4(),
            organisation_id=_ORG_ID,
            run_id=_RUN_ID,
            node_id="node-a",
            attempt=1,
            provider="langfuse",
            host="https://cloud.langfuse.com",
            project_id="proj-1",
            run_tag=f"farna:run_id={_RUN_ID}",
            node_tag="farna:node_id=node-a",
            attempt_tag="farna:attempt=1",
            session_id=_SESSION_ID,
            link=f"https://cloud.langfuse.com/project/proj-1/sessions/{_SESSION_ID}",
            link_kind="session",
            status="session_seen",
            provenance={"trace": "reported"},
            confirmed_at=None,
        )

    async def test_do_get_trace_refs_returns_serialised_models(self) -> None:
        from farna.api.routes import runs as runs_module

        principal = SimpleNamespace(organisation_id=_ORG_ID)
        with (
            patch.object(runs_module, "set_rls_org", AsyncMock()),
            patch.object(runs_module, "set_rls_credential_scope_for_principal", AsyncMock()),
            patch.object(runs_module, "load_trace_refs", AsyncMock(return_value=[self._row()])),
        ):
            result = await runs_module._do_get_trace_refs(self._Factory(), principal, _RUN_ID)

        assert result is not None
        assert len(result) == 1
        assert result[0].node_id == "node-a"
        assert result[0].status == "session_seen"

    async def test_do_get_trace_refs_degrades_to_none_on_operational_error(self) -> None:
        from sqlalchemy.exc import OperationalError

        from farna.api.routes import runs as runs_module

        principal = SimpleNamespace(organisation_id=_ORG_ID)
        with (
            patch.object(runs_module, "set_rls_org", AsyncMock()),
            patch.object(runs_module, "set_rls_credential_scope_for_principal", AsyncMock()),
            patch.object(runs_module, "load_trace_refs", AsyncMock(side_effect=OperationalError("stmt", {}, Exception("boom")))),
        ):
            result = await runs_module._do_get_trace_refs(self._Factory(), principal, _RUN_ID)

        assert result is None

    async def test_do_get_trace_refs_propagates_programming_error(self) -> None:
        from sqlalchemy.exc import ProgrammingError

        from farna.api.routes import runs as runs_module

        principal = SimpleNamespace(organisation_id=_ORG_ID)
        with (
            patch.object(runs_module, "set_rls_org", AsyncMock()),
            patch.object(runs_module, "set_rls_credential_scope_for_principal", AsyncMock()),
            patch.object(runs_module, "load_trace_refs", AsyncMock(side_effect=ProgrammingError("stmt", {}, Exception("missing column")))),
            pytest.raises(ProgrammingError),
        ):
            await runs_module._do_get_trace_refs(self._Factory(), principal, _RUN_ID)

    async def test_do_get_trace_refs_propagates_unexpected_error(self) -> None:
        from farna.api.routes import runs as runs_module

        principal = SimpleNamespace(organisation_id=_ORG_ID)
        with (
            patch.object(runs_module, "set_rls_org", AsyncMock()),
            patch.object(runs_module, "set_rls_credential_scope_for_principal", AsyncMock()),
            patch.object(runs_module, "load_trace_refs", AsyncMock(side_effect=RuntimeError("boom"))),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await runs_module._do_get_trace_refs(self._Factory(), principal, _RUN_ID)

    def test_run_response_defaults_trace_refs_to_none_and_list_item_omits_it(self) -> None:
        from farna.api.routes import runs as runs_module
        from farna.db.models.run import Run

        run = Run(
            id=_RUN_ID,
            pipeline_id=uuid.uuid4(),
            status="complete",
            trigger_type="manual",
            run_number=1,
            queue_priority=5,
            langgraph_thread_id="thread-trace-refs",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        ctx = runs_module._ListPageContext(
            child_rollup={},
            account_labels={},
            trigger_labels={},
            active_count=0,
            concurrency_limit=None,
        )

        item = runs_module._build_list_item(run, ctx)

        assert runs_module.RunResponse.model_fields["trace_refs"].default is None
        assert "trace_refs" not in item

    async def test_get_run_status_route_passes_loaded_trace_refs(self) -> None:
        from decimal import Decimal

        from farna.api.routes import runs as runs_module
        from farna.db.models.run import Run

        run = Run(
            id=_RUN_ID,
            pipeline_id=uuid.uuid4(),
            status="complete",
            trigger_type="manual",
            run_number=1,
            queue_priority=5,
            langgraph_thread_id="thread-trace-refs",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        ref = runs_module.TraceRefResponse(**trace_ref_contract(self._row()))
        principal = SimpleNamespace(organisation_id=_ORG_ID)

        async def _no_retry(fn: Any) -> Any:
            return await fn()

        with (
            patch.object(runs_module, "_run_with_retry", side_effect=_no_retry),
            patch.object(runs_module, "_do_get_run_with_gate", AsyncMock(return_value=(run, False))),
            patch.object(runs_module, "_do_get_binding_snapshot", AsyncMock(return_value=None)),
            patch.object(runs_module, "_do_get_child_run_rollup", AsyncMock(return_value=(Decimal(0), 0))),
            patch.object(runs_module, "_do_get_otel_endpoint", AsyncMock(return_value=None)),
            patch.object(
                runs_module,
                "_do_get_run_observability",
                AsyncMock(return_value=(None, {"active_runs": 0, "concurrency_limit": 5, "waiting": False}, [])),
            ),
            patch.object(runs_module, "_do_get_workspace_inputs", AsyncMock(return_value=None)),
            patch.object(runs_module, "_do_get_capability_deltas", AsyncMock(return_value=[])),
            patch.object(runs_module, "_do_get_deadline_triage", AsyncMock(return_value=[])),
            patch.object(runs_module, "_do_get_run_outputs", AsyncMock(return_value=None)),
            patch.object(runs_module, "_do_get_trace_refs", AsyncMock(return_value=[ref])),
            patch.object(runs_module, "_snapshot_has_agent_pins", return_value=False),
        ):
            response = await runs_module.get_run_status(_RUN_ID, factory=self._Factory(), principal=principal)

        assert response.trace_refs == [ref]
