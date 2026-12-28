"""Unit tests for the otel_bridge metric registry and its off-by-default telemetry.

FAR-2704. Covers three contracts:

1. the registry is the single declaration site (names, kinds, labels);
2. the emit helpers record the exact metric names and label sets the Grafana
   dashboards query - and are no-ops, never exceptions, when no meter exists;
3. OTLP trace export stays OFF when no endpoint is configured: a self-hosted,
   air-gapped instance must never phone home without an explicit setting.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Self, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider as SdkMeterProvider
from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider

from farna.otel_bridge import export as export_module
from farna.otel_bridge.export import (
    INSTRUMENT_NAMES,
    INSTRUMENT_REGISTRY,
    get_instrument,
    record_cost_usd,
    record_hitl_claim_token,
    record_hitl_review,
    record_hitl_review_time,
    record_llm_tokens,
    record_node_duration,
    record_pipeline_run,
    record_run_queue_wait,
    reset_instrument_handles,
    resolve_metrics_endpoint,
    resolve_trace_endpoint,
    run_finished,
    run_started,
    set_hitl_reviews_active,
    setup_otel,
)
from farna.otel_bridge.export import (
    anonymise_id as _anonymise_id,
)
from farna.otel_bridge.handler import LangGraphOtelBridge, normalize_run_outcome
from tests.unit.api.mock_session import configure_mock_session
from tests.unit.otel_bridge.conftest import reset_global_provider, span_processors


class FakeInstrument:
    """Records every add/record/set call an emit helper makes."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.calls: list[tuple[str, float, dict[str, Any]]] = []

    def add(self, value: float, attributes: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.calls.append(("add", value, dict(attributes or {})))

    def record(self, value: float, attributes: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.calls.append(("record", value, dict(attributes or {})))

    def set(self, value: float, attributes: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.calls.append(("set", value, dict(attributes or {})))


class FakeMeter:
    """A meter returning one :class:`FakeInstrument` per instrument name."""

    def __init__(self) -> None:
        self.instruments: dict[str, FakeInstrument] = {}

    def _factory(self, kind: str) -> Callable[..., FakeInstrument]:
        def create(name: str, description: str | None = None, unit: str | None = None, **_kwargs: Any) -> FakeInstrument:
            return self.instruments.setdefault(name, FakeInstrument(kind))

        return create

    def create_counter(self, name: str, **_kwargs: Any) -> FakeInstrument:
        return self._factory("counter")(name)

    def create_histogram(self, name: str, **_kwargs: Any) -> FakeInstrument:
        return self._factory("histogram")(name)

    def create_gauge(self, name: str, **_kwargs: Any) -> FakeInstrument:
        return self._factory("gauge")(name)


@pytest.fixture(autouse=True)
def clean_handles() -> Iterator[None]:
    reset_instrument_handles()
    # FAR-2704: the terminal-sample memo is process-local; clear it so one
    # test's emission cannot suppress another's.
    from farna.core.cost_controller.finalize import reset_terminal_sample_memo

    reset_terminal_sample_memo()
    yield
    reset_instrument_handles()
    reset_terminal_sample_memo()


@pytest.fixture
def fake_meter(monkeypatch: pytest.MonkeyPatch) -> FakeMeter:
    meter = FakeMeter()
    monkeypatch.setattr(export_module, "get_meter", lambda: meter)
    return meter


def _calls(meter: FakeMeter, name: str) -> list[tuple[str, float, dict[str, Any]]]:
    assert name in meter.instruments, f"{name} was never created"
    return meter.instruments[name].calls


# ---------------------------------------------------------------------------
# Registry contract
# ---------------------------------------------------------------------------


def test_registry_declares_every_dashboard_instrument() -> None:
    """The instruments the three shipped dashboards query are all declared."""
    expected = {
        "modulo_pipeline_duration_seconds",
        "modulo_node_duration_seconds",
        "modulo_runs_total",
        "modulo_runs_active",
        "modulo_hitl_reviews_total",
        "modulo_hitl_review_time_seconds",
        "modulo_hitl_reviews_active",
        "modulo_hitl_claim_tokens_total",
        "modulo_cost_usd_total",
        "modulo_llm_tokens_total",
        # SLO-only instrument (queue-wait SLO), no dashboard panel.
        "modulo_run_queue_wait_seconds",
    }
    assert expected <= INSTRUMENT_NAMES
    assert len(INSTRUMENT_NAMES) == len(INSTRUMENT_REGISTRY)


def test_instrument_kinds_match_their_prometheus_shape() -> None:
    kinds = {spec.name: spec.kind for spec in INSTRUMENT_REGISTRY}
    assert kinds["modulo_runs_total"] == "counter"
    assert kinds["modulo_pipeline_duration_seconds"] == "histogram"
    assert kinds["modulo_run_queue_wait_seconds"] == "histogram"
    assert kinds["modulo_runs_active"] == "gauge"


def test_unknown_instrument_name_is_rejected_loudly() -> None:
    with pytest.raises(KeyError):
        get_instrument("modulo_not_a_registry_instrument")


# ---------------------------------------------------------------------------
# Emission contract
# ---------------------------------------------------------------------------


def test_pipeline_run_records_duration_and_status(fake_meter: FakeMeter) -> None:
    record_pipeline_run(pipeline_name="checkout", status="error", duration_seconds=1.25)

    assert _calls(fake_meter, "modulo_pipeline_duration_seconds") == [("record", 1.25, {"span_name": "pipeline.run", "pipeline_name": "checkout"})]
    assert _calls(fake_meter, "modulo_runs_total") == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]


def test_node_duration_uses_the_dashboard_span_name(fake_meter: FakeMeter) -> None:
    record_node_duration(pipeline_name="checkout", node_name="plan", duration_seconds=0.5)
    assert _calls(fake_meter, "modulo_node_duration_seconds") == [("record", 0.5, {"span_name": "node.execute", "pipeline_name": "checkout", "node_name": "plan"})]


def test_llm_tokens_record_both_directions_with_cost_labels(fake_meter: FakeMeter) -> None:
    record_llm_tokens(cost_org_id="o1", cost_pipeline_id="p1", cost_model_id="gpt-x", llm_type="input", tokens=12)
    record_llm_tokens(cost_org_id="o1", cost_pipeline_id="p1", cost_model_id="gpt-x", llm_type="output", tokens=7)

    calls = _calls(fake_meter, "modulo_llm_tokens_total")
    assert calls == [
        ("add", 12, {"cost_org_id": "o1", "cost_pipeline_id": "p1", "cost_model_id": "gpt-x", "llm_type": "input"}),
        ("add", 7, {"cost_org_id": "o1", "cost_pipeline_id": "p1", "cost_model_id": "gpt-x", "llm_type": "output"}),
    ]


def test_zero_or_negative_tokens_are_not_recorded(fake_meter: FakeMeter) -> None:
    record_llm_tokens(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", llm_type="input", tokens=0)
    record_llm_tokens(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", llm_type="output", tokens=-3)
    assert "modulo_llm_tokens_total" not in fake_meter.instruments


def test_cost_and_hitl_and_queue_wait_helpers_record_the_declared_labels(fake_meter: FakeMeter) -> None:
    record_cost_usd(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", usd=0.42)
    record_hitl_review(pipeline_name="checkout", hitl_status="approved")
    record_hitl_review_time(pipeline_name="checkout", seconds=30)
    record_hitl_claim_token(pipeline_name="checkout", status="expired")
    record_run_queue_wait(pipeline_name="checkout", seconds=4)

    assert _calls(fake_meter, "modulo_cost_usd_total") == [("add", 0.42, {"cost_org_id": "o", "cost_pipeline_id": "p", "cost_model_id": "m"})]
    assert _calls(fake_meter, "modulo_hitl_reviews_total") == [("add", 1, {"pipeline_name": "checkout", "hitl_status": "approved"})]
    assert _calls(fake_meter, "modulo_hitl_review_time_seconds") == [("record", 30, {"pipeline_name": "checkout"})]
    assert _calls(fake_meter, "modulo_hitl_claim_tokens_total") == [("add", 1, {"pipeline_name": "checkout", "status": "expired"})]
    assert _calls(fake_meter, "modulo_run_queue_wait_seconds") == [("record", 4, {"pipeline_name": "checkout"})]


def test_emit_cost_usd_metric_emits_each_billable_component_and_skips_junk(fake_meter: FakeMeter) -> None:
    """Only billable, parseable, positive components become cost samples."""
    from farna.core.cost_controller.finalize import _emit_cost_usd_metric

    _emit_cost_usd_metric(
        org_id=uuid.uuid4(),
        pipeline_id=None,
        breakdown=[
            "not-a-dict",
            {"component": "skipped", "billable": False, "amount_usd": "5.00"},
            {"component": "junk", "amount_usd": "not-a-number"},
            {"component": "zero", "amount_usd": "0"},
            {"component": "LLM Tokens", "amount_usd": "1.50"},
        ],
        total="9.00",
    )

    calls = _calls(fake_meter, "modulo_cost_usd_total")
    assert [call[1] for call in calls] == [1.5]
    assert calls[0][2]["cost_model_id"] == "llm_tokens"
    assert calls[0][2]["cost_pipeline_id"] == "unknown"


def test_emit_cost_usd_metric_falls_back_to_unattributed_only_for_a_positive_total(fake_meter: FakeMeter) -> None:
    """No billable component: emit one unattributed sample, unless the total is void."""
    from farna.core.cost_controller.finalize import _emit_cost_usd_metric

    _emit_cost_usd_metric(org_id=uuid.uuid4(), pipeline_id=uuid.uuid4(), breakdown=[], total="3.25")
    _emit_cost_usd_metric(org_id=uuid.uuid4(), pipeline_id=None, breakdown=None, total="0")
    _emit_cost_usd_metric(org_id=uuid.uuid4(), pipeline_id=None, breakdown=None, total="not-a-number")

    calls = _calls(fake_meter, "modulo_cost_usd_total")
    assert [(call[1], call[2]["cost_model_id"]) for call in calls] == [(3.25, "unattributed")]


def test_active_runs_gauge_is_a_level_per_pipeline(fake_meter: FakeMeter) -> None:
    run_started(pipeline_name="checkout")
    run_started(pipeline_name="checkout")
    run_finished(pipeline_name="checkout")
    run_finished(pipeline_name="checkout")
    run_finished(pipeline_name="checkout")

    assert _calls(fake_meter, "modulo_runs_active") == [
        ("set", 1, {"pipeline_name": "checkout"}),
        ("set", 2, {"pipeline_name": "checkout"}),
        ("set", 1, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
    ]


def test_every_emit_helper_is_a_noop_without_a_meter(monkeypatch: pytest.MonkeyPatch) -> None:
    """No metrics SDK: recording must be silent, never raise."""
    monkeypatch.setattr(export_module, "get_meter", lambda: None)

    record_pipeline_run(pipeline_name="p", status="ok", duration_seconds=1)
    record_node_duration(pipeline_name="p", node_name="n", duration_seconds=1)
    record_llm_tokens(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", llm_type="input", tokens=1)
    record_cost_usd(cost_org_id="o", cost_pipeline_id="p", cost_model_id="m", usd=1)
    record_hitl_review(pipeline_name="p", hitl_status="reached")
    record_hitl_review_time(pipeline_name="p", seconds=1)
    record_hitl_claim_token(pipeline_name="p", status="claimed")
    record_run_queue_wait(pipeline_name="p", seconds=1)
    set_hitl_reviews_active(pipeline_name="p", active=0)
    run_started(pipeline_name="p")
    run_finished(pipeline_name="p")

    # FAR-2704 gate: this test must ASSERT the no-op, not merely not raise. With
    # no configured meter the instrument handle is None and an emit is silent.
    assert export_module.get_meter() is None
    assert get_instrument("modulo_runs_total") is None
    assert record_pipeline_run(pipeline_name="p", status="ok", duration_seconds=1) is None
    assert set_hitl_reviews_active(pipeline_name="p", active=0) is None


def test_an_instrument_creation_failure_does_not_break_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    class ExplodingMeter:
        def create_counter(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("sdk unavailable")

    monkeypatch.setattr(export_module, "get_meter", lambda: ExplodingMeter())
    record_pipeline_run(pipeline_name="p", status="ok", duration_seconds=1)  # must not raise


# ---------------------------------------------------------------------------
# Handler wiring: the bridge emits what it can actually observe
# ---------------------------------------------------------------------------


def test_end_run_root_ends_the_span_and_active_gauge_only(fake_meter: FakeMeter) -> None:
    """``end_run_root`` owns the span + active-runs level, NOT the run sample.

    The run-success SLI is emitted by the terminal-status commit
    (``cost_controller.finalize``), because a span callback cannot name the
    authoritative outcome (FAR-2704).
    """
    bridge = LangGraphOtelBridge()
    bridge.set_run_context("org-1", "pipeline-1", "checkout")

    bridge.start_run_root("org-1:run-1")
    assert _calls(fake_meter, "modulo_runs_active")[-1] == ("set", 1, {"pipeline_name": "checkout"})

    bridge.end_run_root()

    assert _calls(fake_meter, "modulo_runs_active")[-1] == ("set", 0, {"pipeline_name": "checkout"})
    assert "modulo_runs_total" not in fake_meter.instruments
    assert "modulo_pipeline_duration_seconds" not in fake_meter.instruments


# ---------------------------------------------------------------------------
# The run sample comes from the terminal-status commit (no root span needed)
# ---------------------------------------------------------------------------


def _terminal_run(status: str) -> MagicMock:
    """A run row whose finalisation produces the empty-segment terminal path."""
    run = MagicMock()
    run.id = uuid.uuid4()
    run.organisation_id = uuid.uuid4()
    run.pipeline_id = uuid.uuid4()
    run.snapshot_id = uuid.uuid4()
    run.status = status
    run.cancellation_requested = False
    run.node_token_usage = None
    run.created_at = datetime.now(UTC)
    run.started_at = datetime.now(UTC)
    return run


@pytest.mark.parametrize(("status", "expected"), [("complete", "ok"), ("failed", "error"), ("cancelled", "error"), ("rejected", "error")])
async def test_a_terminal_run_emits_a_sample_with_no_root_span(
    fake_meter: FakeMeter,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    expected: str,
) -> None:
    """Every terminal status emits ``modulo_runs_total`` without any OTel span.

    Drives ``finalize_cost`` (the authoritative terminal write) with NO bridge
    and NO run root span - the case the old ``end_run_root`` early-return
    dropped for a run with no ``thread_id`` - and for each of the re-raised
    terminal classes (``cancelled`` / ``failed``) as well as ``complete``.
    """
    from farna.core.cost_controller import finalize as finalize_module

    run = _terminal_run("running")
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run)))

    async def _name(*_args: Any, **_kwargs: Any) -> str:
        return "checkout"

    hitl_refresh = AsyncMock()
    monkeypatch.setattr(finalize_module, "_metrics_pipeline_name", _name)
    monkeypatch.setattr(finalize_module, "_refresh_hitl_active_level", hitl_refresh)

    with patch("farna.core.cost_controller.finalize.update_run_status", new=AsyncMock()):
        await finalize_module.finalize_cost(
            session,
            run_id=run.id,
            org_id=run.organisation_id,
            status=status,
            segment_node_token_usage=None,
            segment_completed_node_outputs=None,
            node_type_map={},
            is_terminal=True,
        )

    assert _calls(fake_meter, "modulo_runs_total") == [("add", 1, {"pipeline_name": "checkout", "status": expected})]
    duration_calls = _calls(fake_meter, "modulo_pipeline_duration_seconds")
    assert len(duration_calls) == 1
    assert duration_calls[0][2] == {"span_name": "pipeline.run", "pipeline_name": "checkout"}
    hitl_refresh.assert_awaited_once()


async def test_an_already_terminal_run_does_not_emit_a_second_sample(
    fake_meter: FakeMeter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A duplicate/backfill finalisation of a terminal row emits no extra sample."""
    from farna.core.cost_controller import finalize as finalize_module

    run = _terminal_run("complete")
    session = configure_mock_session(AsyncMock(), allow_empty_execute=True)
    session.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=run)))

    async def _name(*_args: Any, **_kwargs: Any) -> str:
        return "checkout"

    monkeypatch.setattr(finalize_module, "_metrics_pipeline_name", _name)
    monkeypatch.setattr(finalize_module, "_refresh_hitl_active_level", AsyncMock())

    with patch("farna.core.cost_controller.finalize.update_run_status", new=AsyncMock()):
        await finalize_module.finalize_cost(
            session,
            run_id=run.id,
            org_id=run.organisation_id,
            status="complete",
            segment_node_token_usage=None,
            segment_completed_node_outputs=None,
            node_type_map={},
            is_terminal=True,
        )

    assert "modulo_runs_total" not in fake_meter.instruments


# ---------------------------------------------------------------------------
# Pending-HITL gauge: an absolute, database-derived level
# ---------------------------------------------------------------------------


def test_hitl_active_gauge_is_an_absolute_level_that_returns_to_zero(fake_meter: FakeMeter) -> None:
    """The gauge SETS the DB count, so expiry / supersede / cancel drop it to 0.

    The old helper incremented in the worker and decremented in the API - two
    process memories - so the level only grew and ``sum(...)`` never returned
    to zero. The absolute setter makes the database the single source, so the
    count after a cancelled/expired run is 0 and the gauge follows it down.
    """
    set_hitl_reviews_active(pipeline_name="checkout", active=2)
    set_hitl_reviews_active(pipeline_name="checkout", active=0)

    assert _calls(fake_meter, "modulo_hitl_reviews_active") == [
        ("set", 2, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
    ]


class _HitlTransitionSession:
    """Session double for the REAL ``HITLManager`` transition methods.

    Dispatches on the compiled statement text, the way sibling unit doubles do:
    the expiry UPDATE answers rows (``.all()``), the decision UPDATE answers the
    claim id (``.scalar_one_or_none()``), the pipeline-name SELECT answers the
    name, and the pending-gates COUNT answers a scripted sequence so the gauge
    can be observed dropping after the decision.
    """

    def __init__(self, *, expired_rows: list[Any] | None, gate: Any, counts: list[int], pipeline_name: str = "checkout") -> None:
        self.expired_rows = expired_rows or []
        self.gate = gate
        self.counts = list(counts)
        self.pipeline_name = pipeline_name
        self.claim_id = uuid.uuid4()
        self.statements: list[str] = []
        self.count_statements: list[Any] = []

    async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        text = str(stmt)
        self.statements.append(text)
        result = MagicMock()
        lowered = text.lower()
        if "count(" in lowered:
            self.count_statements.append(stmt)
            result.scalar_one = MagicMock(return_value=self.counts.pop(0))
        elif lowered.startswith("select pipelines.name"):
            result.scalar_one_or_none = MagicMock(return_value=self.pipeline_name)
        elif lowered.startswith("update hitl_claims") and "decision_at" in lowered:
            # The decision UPDATE stamps decision_at and returns the claim id.
            result.scalar_one_or_none = MagicMock(return_value=self.claim_id)
        elif lowered.startswith("update hitl_claims"):
            # The claim-TTL expiry UPDATE (decision is still NULL) returns rows.
            result.all = MagicMock(return_value=list(self.expired_rows))
        else:  # pragma: no cover - an unexpected statement is a test bug
            raise AssertionError(f"unexpected statement: {text}")
        return result

    async def get(self, *_args: Any, **_kwargs: Any) -> Any:
        return self.gate

    def get_bind(self) -> MagicMock:  # pragma: no cover - not used on these paths
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        return bind


def _expired_row(pipeline_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(run_id=uuid.uuid4(), review_id="gate-1", pipeline_id=pipeline_id)


def _decided_gate(pipeline_id: uuid.UUID) -> MagicMock:
    gate = MagicMock()
    gate.pipeline_id = pipeline_id
    gate.created_at = datetime.now(UTC)
    gate.claimed_at = datetime.now(UTC)
    return gate


async def test_hitl_manager_publishes_the_database_count_after_expiry_and_decision(fake_meter: FakeMeter) -> None:
    """Drive the REAL ``expire_stale`` and ``_decide``; the gauge follows the DB.

    The prior version of this test called ``sync_active_gauge`` with a fake
    count, so it never exercised expiry or a decision - it only proved that a
    setter sets. Here the transition methods themselves run: ``expire_stale``
    (claim TTL passed) and ``_decide`` (a human approved), each re-deriving the
    level from the count query, which drops 1 -> 0 as the gate leaves the
    pending set.
    """
    from farna.core.hitl_manager import HITLManager

    pipeline_id = uuid.uuid4()
    org_id = uuid.uuid4()
    session = _HitlTransitionSession(
        expired_rows=[_expired_row(pipeline_id)],
        gate=_decided_gate(pipeline_id),
        counts=[1, 0],
    )
    manager = HITLManager()

    with patch("farna.core.hitl_manager.unpark_parked_run", new=AsyncMock()):
        assert await manager.expire_stale(session, org_id) == [{"run_id": session.expired_rows[0].run_id, "review_id": "gate-1"}]
        await manager._decide(
            session,
            run_id=session.expired_rows[0].run_id,
            review_id="gate-1",
            org_id=org_id,
            claim_token="opaque-token",
            decision="approved",
        )

    # Expiry re-derives a level of 1; the decision takes it back to 0.
    assert _calls(fake_meter, "modulo_hitl_reviews_active") == [
        ("set", 1, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
    ]
    # The decision is the reviewed transition, not merely a level change.
    assert ("add", 1, {"pipeline_name": "checkout", "hitl_status": "approved"}) in _calls(fake_meter, "modulo_hitl_reviews_total")
    # ... and the expiry emitted the claim-token signal for the expired claim.
    assert ("add", 1, {"pipeline_name": "checkout", "status": "expired"}) in _calls(fake_meter, "modulo_hitl_claim_tokens_total")
    assert len(session.count_statements) == 2


async def test_the_pending_gauge_excludes_terminal_runs_so_a_cancellation_releases_it(fake_meter: FakeMeter) -> None:
    """A cancelled run leaves the pending count, so the gauge returns to zero.

    ``sync_active_gauge`` is the ONLY source of the level, and its count query
    excludes every terminal run status. A cancellation therefore removes the
    gate from the count without any decrement bookkeeping - the mechanism the
    old process-local counter lacked. This drives the count to 0 the way a
    cancellation does and asserts BOTH the emitted level and the SQL predicate
    that produces it.
    """
    from sqlalchemy.dialects import postgresql

    from farna.core.hitl_manager import HITLManager
    from farna.lifecycle import TERMINAL_STATUSES
    from farna.vocab_compat import to_storage_status

    pipeline_id = uuid.uuid4()
    session = _HitlTransitionSession(expired_rows=[], gate=_decided_gate(pipeline_id), counts=[1, 0])
    manager = HITLManager()

    await manager.sync_active_gauge(session, org_id=uuid.uuid4(), pipeline_id=pipeline_id, pipeline_name="checkout")
    await manager.sync_active_gauge(session, org_id=uuid.uuid4(), pipeline_id=pipeline_id, pipeline_name="checkout")

    assert _calls(fake_meter, "modulo_hitl_reviews_active") == [
        ("set", 1, {"pipeline_name": "checkout"}),
        ("set", 0, {"pipeline_name": "checkout"}),
    ]
    assert len(session.count_statements) == 2
    for count_stmt in session.count_statements:
        count_sql = str(count_stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        assert "runs.status NOT IN" in count_sql, "the pending-gate count must exclude terminal runs"
        for terminal in sorted(TERMINAL_STATUSES):
            stored = to_storage_status(terminal)
            assert stored in count_sql, f"the pending-gate count must exclude the terminal status {stored!r}"


def test_llm_end_records_prompt_and_completion_tokens(fake_meter: FakeMeter) -> None:
    bridge = LangGraphOtelBridge(org_id="org-1", pipeline_id="pipeline-1")
    llm_output = {"token_usage": {"prompt_tokens": 9, "completion_tokens": 4}}
    bridge._record_llm_token_metric(llm_output, "langgraph.llm.gpt-x")

    # FAR-2704: the tenant/pipeline label values are the SAME anonymised hashes
    # the span attributes carry - never the raw ids (cardinality + consent).
    anon_org = _anonymise_id("org-1")
    anon_pipeline = _anonymise_id("pipeline-1")
    assert anon_org != "org-1"
    assert anon_pipeline != "pipeline-1"
    assert _calls(fake_meter, "modulo_llm_tokens_total") == [
        ("add", 9, {"cost_org_id": anon_org, "cost_pipeline_id": anon_pipeline, "cost_model_id": "gpt-x", "llm_type": "input"}),
        ("add", 4, {"cost_org_id": anon_org, "cost_pipeline_id": anon_pipeline, "cost_model_id": "gpt-x", "llm_type": "output"}),
    ]


def test_the_outermost_chain_span_is_not_recorded_as_a_node_duration(fake_meter: FakeMeter) -> None:
    """The run's own graph span is the run, not a node."""
    bridge = LangGraphOtelBridge()
    bridge.set_run_context("org-1", "pipeline-1", "checkout")

    root_chain = UUID("22222222-2222-2222-2222-222222222222")
    node = UUID("33333333-3333-3333-3333-333333333333")
    bridge.on_chain_start({"name": "MyGraph"}, {}, run_id=root_chain)
    bridge.on_chain_start({"name": "plan"}, {}, run_id=node, parent_run_id=root_chain)
    bridge.on_chain_end({}, run_id=node)
    bridge.on_chain_end({}, run_id=root_chain)

    node_calls = _calls(fake_meter, "modulo_node_duration_seconds")
    assert [call[2]["node_name"] for call in node_calls] == ["plan"]
    assert node_calls[0][2] == {"span_name": "node.execute", "pipeline_name": "checkout", "node_name": "plan"}


def test_span_bookkeeping_is_popped_when_the_span_end_is_cancelled(fake_meter: FakeMeter) -> None:
    """A cancelled span must not leave per-run bookkeeping behind."""
    bridge = LangGraphOtelBridge()
    run_id = UUID("44444444-4444-4444-4444-444444444444")
    bridge.on_chain_start({"name": "node"}, {}, run_id=run_id)
    assert str(run_id) in bridge._span_started_at

    bridge.on_chain_error(asyncio.CancelledError(), run_id=run_id)

    assert str(run_id) not in bridge._spans
    assert str(run_id) not in bridge._span_started_at
    assert str(run_id) not in bridge._span_names
    assert str(run_id) not in bridge._span_is_root_chain


# ---------------------------------------------------------------------------
# Off-by-default OTLP trace export
# ---------------------------------------------------------------------------


def _empty_settings(_monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the Pydantic setting resolve to empty (the air-gap default).

    ``resolve_trace_endpoint`` now reads ``get_settings().otlp_traces_endpoint``
    FIRST, so tests that exercise the environment fallbacks must neutralise the
    setting - a developer's ``.env`` must not leak into them.
    """
    _monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(otlp_traces_endpoint=""))


def _no_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    _empty_settings(monkeypatch)
    monkeypatch.delenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)


def test_resolve_trace_endpoint_is_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_endpoint(monkeypatch)
    assert resolve_trace_endpoint() is None


def test_resolve_trace_endpoint_treats_blank_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_endpoint(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", "   ")
    assert resolve_trace_endpoint() is None


def test_resolve_trace_endpoint_prefers_the_product_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    _empty_settings(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", "http://collector:4318/v1/traces")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://legacy:4318/v1/traces")
    assert resolve_trace_endpoint() == "http://collector:4318/v1/traces"


def test_resolve_trace_endpoint_falls_back_to_the_standard_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_endpoint(monkeypatch)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://legacy:4318/v1/traces")
    assert resolve_trace_endpoint() == "http://legacy:4318/v1/traces"


def test_resolve_trace_endpoint_reads_the_pydantic_setting_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """A value supplied through ``.env`` must win over the raw environment.

    The bug: the resolver scanned ``os.environ`` only, so a deployment that
    configured the setting in ``.env`` (which Pydantic reads into the model)
    got a permanently blank endpoint and exported nothing.
    """
    monkeypatch.delenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr("farna.settings.get_settings", lambda: SimpleNamespace(otlp_traces_endpoint="http://from-dotenv:4318/v1/traces"))
    assert resolve_trace_endpoint() == "http://from-dotenv:4318/v1/traces"


def test_metrics_endpoint_rewrites_the_traces_signal_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """The metric exporter must POST to ``/v1/metrics``, never ``/v1/traces``.

    The bug: the metrics URL fell back to the traces URL verbatim, so every
    batch went to the trace pipeline and no metric could ever arrive.
    """
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    assert resolve_metrics_endpoint("http://collector:4318/v1/traces") == "http://collector:4318/v1/metrics"
    # The collector's base URL (no signal path) gains the metrics path.
    assert resolve_metrics_endpoint("http://collector:4318") == "http://collector:4318/v1/metrics"
    assert resolve_metrics_endpoint("http://collector:4318/v1/traces/") == "http://collector:4318/v1/metrics"
    # None means telemetry is off entirely.
    assert resolve_metrics_endpoint(None) is None


def test_an_explicit_metrics_endpoint_wins_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    """``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` is used exactly as the operator gave it."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "https://metrics.example.com/otel/v1/metrics")
    assert resolve_metrics_endpoint("http://collector:4318/v1/traces") == "https://metrics.example.com/otel/v1/metrics"


def test_no_otlp_exporter_is_created_when_the_endpoint_setting_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Telemetry on + no endpoint = stdout only; nothing leaves the process."""
    reset_global_provider()
    _no_endpoint(monkeypatch)
    try:
        with (
            patch("farna.otel_bridge.export.OTLPSpanExporter") as mock_exporter,
            patch("farna.otel_bridge.export.OTLPMetricExporter") as mock_metric_exporter,
        ):
            setup_otel(service_name="air-gap", telemetry_enabled=True)
        mock_exporter.assert_not_called()
        mock_metric_exporter.assert_not_called()
        processors = span_processors(cast(SdkTracerProvider, trace.get_tracer_provider()))
        assert len(processors) == 1, "only the stdout debug exporter may be registered"
        # No MeterProvider was installed: the API still returns its no-op proxy,
        # and get_meter() reports "unconfigured" instead of handing back a proxy
        # meter that silently swallows every record.
        assert not isinstance(metrics.get_meter_provider(), SdkMeterProvider)
        assert export_module.get_meter() is None
    finally:
        reset_global_provider()


def test_an_endpoint_installs_a_real_meter_provider_and_instruments(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit endpoint must produce a REAL meter provider, not the proxy.

    This is the defect the gate caught: ``get_meter()`` used to accept the SDK's
    ``_ProxyMeterProvider`` as "configured", so every helper recorded into a
    no-op and no series ever reached the collector.
    """
    reset_global_provider()
    _empty_settings(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", "http://collector:4318/v1/traces")
    # The real reader starts an export thread against a live endpoint; a stub
    # reader keeps this a unit test while still proving the provider the bridge
    # records into is the SDK one. The stub must carry a CONCRETE (empty)
    # per-instrument cardinality-limit map: a bare MagicMock attribute makes the
    # SDK compare an int against a MagicMock on the first measurement, and any
    # module that cached an instrument on this provider (e.g. the cost or
    # lifecycle counters) then raises when a later test records into it.
    stub_reader = MagicMock()
    stub_reader._instrument_class_cardinality_limit = {}
    try:
        with (
            patch("farna.otel_bridge.export.OTLPSpanExporter"),
            patch("farna.otel_bridge.export.OTLPMetricExporter") as mock_metric_exporter,
            patch("farna.otel_bridge.export.PeriodicExportingMetricReader", return_value=stub_reader),
        ):
            setup_otel(service_name="probe", telemetry_enabled=True)

        mock_metric_exporter.assert_called_once()
        # FAR-2704: the metric exporter gets the METRICS signal path, derived
        # from the traces endpoint - not the traces URL verbatim.
        assert mock_metric_exporter.call_args.kwargs["endpoint"] == "http://collector:4318/v1/metrics"
        provider = metrics.get_meter_provider()
        assert isinstance(provider, SdkMeterProvider)
        meter = export_module.get_meter()
        assert meter is not None
        assert not meter.__class__.__name__.startswith("_Proxy")
        # A real instrument handle is created, and recording reaches it.
        counter = export_module.get_instrument("modulo_runs_total")
        assert counter is not None
        record_pipeline_run(pipeline_name="checkout", status="ok", duration_seconds=1.0)
    finally:
        reset_global_provider()


def test_reenabling_telemetry_binds_metrics_to_a_live_meter_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disable -> re-enable must not leave metrics on the shut-down provider.

    ``metrics.set_meter_provider()`` is once-per-process (opentelemetry-sdk >=
    1.24), so after ``toggle_telemetry(False)`` shuts the meter provider down a
    later re-enable cannot replace the process-global provider: it stays on the
    dead one. ``get_meter()`` must resolve from the module's own swapped handle
    (``_meter_provider``) so instruments rebind to the NEW provider.
    """
    reset_global_provider()
    _empty_settings(monkeypatch)
    monkeypatch.setenv("FARNA_CONTROL_OTLP_TRACES_ENDPOINT", "http://collector:4318/v1/traces")

    def _fresh_reader(*_args: object, **_kwargs: object) -> MagicMock:
        reader = MagicMock()
        reader._instrument_class_cardinality_limit = {}
        return reader

    try:
        with (
            patch("farna.otel_bridge.export.OTLPSpanExporter"),
            patch("farna.otel_bridge.export.OTLPMetricExporter"),
            patch("farna.otel_bridge.export.PeriodicExportingMetricReader", side_effect=_fresh_reader),
        ):
            setup_otel(service_name="probe", telemetry_enabled=True)
            assert export_module.get_meter() is not None
            first_global = metrics.get_meter_provider()
            assert isinstance(first_global, SdkMeterProvider)

            # Toggle off: the meter provider is shut down and cleared.
            setup_otel(service_name="probe", telemetry_enabled=False)
            assert export_module.get_meter() is None

            # Toggle back on: the global provider cannot be replaced, but the
            # bridge must record against the freshly installed one regardless.
            setup_otel(service_name="probe", telemetry_enabled=True)
            assert metrics.get_meter_provider() is first_global, "the global provider is once-per-process and cannot be swapped"
            assert export_module.get_meter() is not None, "get_meter must follow the module handle, not the dead global"
            assert export_module.get_instrument("modulo_runs_total") is not None
            record_pipeline_run(pipeline_name="checkout", status="ok", duration_seconds=1.0)
    finally:
        reset_global_provider()


def test_run_outcome_normalisation_is_explicit() -> None:
    assert normalize_run_outcome("complete") == "ok"
    for status in ("failed", "cancelled", "rejected", "check_failed", "cost_ceiling_exceeded", None):
        assert normalize_run_outcome(status) == "error"


# ---------------------------------------------------------------------------
# FAR-2704: EVERY terminal writer emits the run sample - no bypass path
#
# `finalize_cost` is not the only terminal write. Three others never reach it:
# the derived-deadline (compensating cost) writer, the dispatcher reconcile
# terminalizers (raw UPDATEs) and `fail_run_terminal` (the 11-call-site raw
# failure write). Before `emit_terminal_run_telemetry` existed none of them
# emitted a `modulo_runs_total` sample, so a failing run on those paths never
# reached the error-ratio SLO and a review expiry never released the gauge.
# ---------------------------------------------------------------------------


class _NoopTxn:
    """An async no-op transaction context manager."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _TelemetrySession:
    """Session double for the terminal-telemetry reads (RLS + name + count).

    ``emit_terminal_run_telemetry_for_id`` opens its own session, sets the RLS
    org (a no-op on this SQLite-reporting bind) and re-selects the run; the
    emitter then reads the pipeline name and the pending-gate count. Each read
    is answered by statement shape.
    """

    def __init__(self, *, run: Any = None, pipeline_name: str = "checkout", pending: int = 0) -> None:
        self.run = run
        self.pipeline_name = pipeline_name
        self.pending = pending
        self.info: dict[str, Any] = {}
        self.statements: list[str] = []
        self.count_statements: list[Any] = []

    def in_transaction(self) -> bool:
        return True

    def get_bind(self) -> MagicMock:
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        return bind

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    def begin(self) -> _NoopTxn:
        return _NoopTxn()

    async def flush(self) -> None:
        return None

    async def execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        text = str(stmt)
        self.statements.append(text)
        lowered = text.lower()
        result = MagicMock()
        if "count(" in lowered:
            self.count_statements.append(stmt)
            result.scalar_one = MagicMock(return_value=self.pending)
        elif "from runs" in lowered and self.run is not None:
            result.scalar_one_or_none = MagicMock(return_value=self.run)
        else:
            result.scalar_one_or_none = MagicMock(return_value=self.pipeline_name)
        return result


class _FailConn:
    """The terminal-fail UPDATE connection: the fenced write returns a row."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    def begin(self) -> _NoopTxn:
        return _NoopTxn()

    async def execute(self, *_args: Any, **_kwargs: Any) -> MagicMock:
        result = MagicMock()
        result.fetchone = MagicMock(return_value=(uuid.uuid4(),))
        return result


class _FailEngine:
    """Engine double whose ``connect()`` yields :class:`_FailConn`."""

    def connect(self) -> _FailConn:
        return _FailConn()


def _sample_calls(fake_meter: FakeMeter) -> list[tuple[str, float, dict[str, Any]]]:
    return _calls(fake_meter, "modulo_runs_total")


async def test_the_derived_deadline_writer_emits_exactly_one_run_sample(fake_meter: FakeMeter) -> None:
    """The derived-cost terminal writer (deadline / age gate / cancel salvage).

    It never calls ``finalize_cost``, so it is one of the bypass paths.
    """
    from farna.core.cost_controller import finalize as finalize_module

    run = _terminal_run("failed")
    session = _TelemetrySession(run=run, pending=0)
    assembled = (Decimal("1.00"), [{"component": "sandbox_infra", "amount_usd": "1.00", "billable": True}])
    with (
        patch.object(finalize_module, "_assemble_derived_breakdown", new=MagicMock(return_value=assembled)),
        patch.object(finalize_module, "update_run_status", new=AsyncMock(return_value=run)),
        patch.object(finalize_module, "_write_derived_ledger_block", new=AsyncMock()),
        patch.object(finalize_module, "_record_terminal_analytics", new=AsyncMock()),
    ):
        await finalize_module._write_derived_deadline_terminal(
            session,
            run=run,
            run_id=run.id,
            org_id=run.organisation_id,
            status="failed",
            error_code="node_deadline_exceeded",
            error_detail="deadline",
            wall_hours=1.0,
            derived_from="node_deadline_watchdog",
            sandbox_evidence=True,
        )

    assert _sample_calls(fake_meter) == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]
    assert _calls(fake_meter, "modulo_hitl_reviews_active") == [("set", 0, {"pipeline_name": "checkout"})]


async def test_the_cron_terminalizer_emits_exactly_one_run_sample(fake_meter: FakeMeter) -> None:
    """A dispatcher-reconcile terminalizer (here ``hitl_review_expired``).

    ``_terminalize_run_facts`` is the single post-commit point every raw
    terminalizer's ids flow through, so asserting it here covers the class
    (``executor_stalled`` / ``no_progress`` / ``dispatch_failed`` / ...).
    """
    from farna.core import cron_helpers as cron_module

    run = _terminal_run("cancelled")
    session = _TelemetrySession(run=run, pending=0)
    with (
        patch.object(cron_module, "_open_factory", lambda: lambda: session),
        patch.object(cron_module, "_record_fact_for_terminalized_run", new=AsyncMock()),
        patch.object(cron_module, "_attribute_age_gate_derived_cost", new=AsyncMock()),
        patch.object(cron_module, "_record_terminalisation_audits", new=AsyncMock()),
        patch.object(cron_module, "record_review_expiry_outcomes", new=AsyncMock()),
    ):
        await cron_module._terminalize_run_facts(
            terminalized_run_ids=[(run.id, run.organisation_id)],
            age_gate_run_ids=[],
            facts_max=25,
            summary=cron_module._dispatcher_summary(),
            stage=None,
        )

    assert _sample_calls(fake_meter) == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]
    assert _calls(fake_meter, "modulo_hitl_reviews_active") == [("set", 0, {"pipeline_name": "checkout"})]


async def test_fail_run_terminal_emits_exactly_one_run_sample(fake_meter: FakeMeter) -> None:
    """The raw terminal-fail writer covers all 11 of its call sites with one call."""
    from farna.core import pipeline_execution as pe_module

    run = _terminal_run("running")
    session = _TelemetrySession(run=run, pending=0)
    with (
        patch.object(pe_module, "_bound_hot_runs_row_lock", new=AsyncMock()),
        patch.object(pe_module, "_advance_journeys_from_stored_refs", new=AsyncMock()),
        patch.object(pe_module, "_record_fact_for_terminal_failed_run", new=AsyncMock()),
        patch.object(pe_module, "_close_attempt_for_terminal_row", new=AsyncMock()),
        patch.object(pe_module, "engine_session_factory", lambda _aeng: lambda: session),
    ):
        landed = await pe_module.fail_run_terminal(
            _FailEngine(),
            str(run.id),
            str(run.organisation_id),
            error_code="executor_stalled",
            error_detail="claimed but never dispatched a node",
        )

    assert landed is True
    assert _sample_calls(fake_meter) == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]
    assert _calls(fake_meter, "modulo_hitl_reviews_active") == [("set", 0, {"pipeline_name": "checkout"})]


async def test_two_terminal_paths_on_one_run_emit_one_sample(fake_meter: FakeMeter) -> None:
    """``fail_run_terminal`` then a re-finalise must not double count.

    The watchdog path writes the raw terminal row and is then re-finalised for
    cost; both now emit, so the process-local memo is what keeps the SLO at
    exactly one sample per run.
    """
    from farna.core import pipeline_execution as pe_module
    from farna.core.cost_controller import finalize as finalize_module

    run = _terminal_run("failed")
    session = _TelemetrySession(run=run, pending=0)
    assembled = (Decimal("1.00"), [{"component": "sandbox_infra", "amount_usd": "1.00", "billable": True}])
    with (
        patch.object(pe_module, "_bound_hot_runs_row_lock", new=AsyncMock()),
        patch.object(pe_module, "_advance_journeys_from_stored_refs", new=AsyncMock()),
        patch.object(pe_module, "_record_fact_for_terminal_failed_run", new=AsyncMock()),
        patch.object(pe_module, "_close_attempt_for_terminal_row", new=AsyncMock()),
        patch.object(pe_module, "engine_session_factory", lambda _aeng: lambda: session),
        patch.object(finalize_module, "_assemble_derived_breakdown", new=MagicMock(return_value=assembled)),
        patch.object(finalize_module, "update_run_status", new=AsyncMock(return_value=run)),
        patch.object(finalize_module, "_write_derived_ledger_block", new=AsyncMock()),
        patch.object(finalize_module, "_record_terminal_analytics", new=AsyncMock()),
    ):
        await pe_module.fail_run_terminal(
            _FailEngine(),
            str(run.id),
            str(run.organisation_id),
            error_code="executor_stalled",
            error_detail="stalled",
        )
        await finalize_module._write_derived_deadline_terminal(
            session,
            run=run,
            run_id=run.id,
            org_id=run.organisation_id,
            status="failed",
            error_code="executor_stalled",
            error_detail="stalled",
            wall_hours=1.0,
            derived_from="node_deadline_watchdog",
            sandbox_evidence=True,
        )

    assert _sample_calls(fake_meter) == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]


async def test_advance_terminalised_run_emits_exactly_one_run_sample(fake_meter: FakeMeter) -> None:
    """The shared sweep advance funnel emits the SLO sample (FAR-2704).

    ``saq_worker.stale_run_recovery_sweep`` and
    ``saq_worker.reconcile_pipeline_slots`` both terminalise runs through
    ``run_terminal_advance.advance_terminalised_run``, whose raw sweep UPDATEs
    never reach ``finalize_cost``. Calling the funnel twice for one run id
    proves the emission is memo-idempotent: the heartbeat-stale /
    never_dispatched / queue.expired / worker_orphaned / zero-progress failures
    reach the error-ratio SLO without double counting.
    """
    from farna.core import run_terminal_advance as advance_module

    run = _terminal_run("failed")
    session = _TelemetrySession(run=run, pending=0)
    with (
        patch.object(advance_module, "advance_journeys_from_stored_refs", new=AsyncMock()),
        patch.object(advance_module, "record_terminal_failed_fact", new=AsyncMock()),
        patch.object(advance_module, "async_sessionmaker", lambda *_args, **_kwargs: lambda: session),
        patch("farna.core.audit_logger.background.record_run_state_change_audits", new=AsyncMock()),
    ):
        await advance_module.advance_terminalised_run(MagicMock(), run.id, run.organisation_id, source="test_sweep")
        await advance_module.advance_terminalised_run(MagicMock(), run.id, run.organisation_id, source="test_sweep")

    assert _sample_calls(fake_meter) == [("add", 1, {"pipeline_name": "checkout", "status": "error"})]
