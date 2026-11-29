"""LangGraph → OpenTelemetry bridge.

Translates LangChain/LangGraph callback events into OpenTelemetry spans with
correct parent-child propagation via run_id / parent_run_id.

Import contract (enforced by import-linter):
  This module MUST NOT import farna.core.pipeline_engine, hitl_manager, or
  eval_engine. It is a pure instrumentation adapter with no business logic.
"""

import asyncio
import logging
import secrets
import threading
import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult, LLMResult
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import NonRecordingSpan, Span, SpanContext, Status, StatusCode, TraceFlags, set_span_in_context

from farna.otel_bridge.export import (
    anonymise_id,
    record_llm_tokens,
    record_node_duration,
    record_pipeline_run,
    run_finished,
    run_started,
)
from farna.otel_bridge.trace_id import trace_id_int_for_thread

_log = logging.getLogger(__name__)


# One anonymiser for span attributes AND metric label values
# (``export.anonymise_id``), kept under the historical private name so existing
# call sites and tests read the same function.
_anonymise_id = anonymise_id


#: Terminal run statuses that count as a SUCCESSFUL run for the SLO.
_SUCCESSFUL_RUN_STATUSES = frozenset({"complete"})

#: Run statuses that are NOT terminal: a run in one of these has not finished,
#: so it must not produce a ``modulo_runs_total`` sample (a HITL pause would
#: otherwise be counted as an error every time a gate fires). The run is counted
#: when its resumed execution reaches a terminal status.
_NON_TERMINAL_RUN_STATUSES = frozenset({"pending", "queued", "claimed", "running", "awaiting_human"})


def normalize_run_outcome(status: str | None) -> str:
    """Map a committed run status onto the SLI's ``ok`` / ``error`` buckets.

    Only a ``complete`` run is ``ok``. Every other committed TERMINAL status
    (``failed``, ``cancelled``, ``rejected``, ``eval_failed``, ...) counts as
    ``error``, because the SLO is "runs that terminated successfully".
    """
    return "ok" if (status or "").strip().lower() in _SUCCESSFUL_RUN_STATUSES else "error"


def is_terminal_run_status(status: str | None) -> bool:
    """Return True when *status* is a terminal run status (not a pause/queued state)."""
    normalized = (status or "").strip().lower()
    return bool(normalized) and normalized not in _NON_TERMINAL_RUN_STATUSES


def _error_category_for_export(error: BaseException) -> str:
    """Return the error category exported on an OTel error span.

    Only the exception CLASS NAME (the error category) is exported — never the
    exception message or a stack trace.  This matches the opt-in consent copy
    ("Error category frequencies (no error messages or stack traces)") and
    ``docs/operations/network-egress.md`` ("sanitised error categories").  The
    full detail stays in local-only log sinks.
    """
    return type(error).__name__ or "Exception"


class LangGraphOtelBridge(BaseCallbackHandler):
    """Translates LangGraph/LangChain lifecycle callbacks into OTel spans.

    Attach to a LangGraph run via the ``callbacks`` parameter:

        bridge = LangGraphOtelBridge()
        graph.invoke(state, config={"callbacks": [bridge]})

    Spans are created with the active OTel tracer and linked to a parent span
    using ``parent_run_id`` when provided by LangGraph.

    Run-scoped deterministic trace ids (FAR-198): call :meth:`start_run_root`
    before streaming the graph and :meth:`end_run_root` in a ``finally``. The
    root span carries the deterministic trace id derived from the LangGraph
    thread id, and every bridge-created span inherits it — so the exported
    OTel spans carry the SAME ``trace_id`` the API reports on ``RunResponse``.
    """

    def __init__(
        self,
        tracer: trace.Tracer | None = None,
        tracer_name: str = "modulo.langgraph",
        org_id: str | None = None,
        pipeline_id: str | None = None,
    ) -> None:
        super().__init__()
        # Accept an injected tracer so tests can provide a TracerProvider with
        # an InMemorySpanExporter without mutating the global OTel state.
        self._tracer: trace.Tracer = tracer or trace.get_tracer(tracer_name)
        # Maps str(run_id) → active Span for that run.  Entries are removed
        # on end/error so the dict stays bounded to the depth of the call stack.
        self._spans: dict[str, Span] = {}
        # Maps str(run_id) → 16-hex span id for every span ever started by this
        # bridge instance (FAR-198 per-node span ids). The executor reads a
        # node's span id AFTER its chain-end event has fired, at which point
        # the span is already ended and popped from ``_spans`` — so the id is
        # recorded at start time. Bounded per run (one bridge per executor).
        self._span_ids: dict[str, str] = {}
        # The run root span (deterministic trace id) set by start_run_root().
        # Every bridge span inherits it as parent when no LangGraph parent
        # run_id is available.
        self._root_span: Span | None = None
        # Protects _spans from concurrent access in async/coroutine contexts.
        self._lock = threading.Lock()
        # Run context - set by set_run_context() or constructor.
        self._org_id: str | None = org_id
        self._pipeline_id: str | None = pipeline_id
        # Metric context (FAR-2704). ``pipeline_name`` is the dashboard/SLO
        # label; when the caller does not supply one the value is "unknown"
        # rather than an invented id, so a panel can never misattribute a run.
        self._pipeline_name: str = "unknown"
        self._run_started_at: float | None = None
        # Per-span start bookkeeping so the bridge can record node durations
        # when a span ends. Keys are str(run_id); entries are removed on end.
        self._span_started_at: dict[str, float] = {}
        self._span_names: dict[str, str] = {}
        # FAR-2704: True for the run's OUTERMOST chain span (the graph
        # invocation). Its duration is the whole run, already measured by the
        # pipeline-duration histogram, so it must not also be recorded as a
        # node duration (which would double-count the graph's own time and
        # swamp the "slowest nodes" panel). Latched on the FIRST chain span the
        # bridge sees: exactly one span per bridge is the root, so a node can
        # never be mistaken for it.
        self._span_is_root_chain: dict[str, bool] = {}
        self._root_chain_seen = False

    def set_run_context(self, org_id: str, pipeline_id: str, pipeline_name: str | None = None) -> None:
        """Set the org/pipeline ids attached (anonymised) to subsequently started spans.

        *pipeline_name* is optional and only used as a metric label (the
        dashboard/SLO ``pipeline_name`` label). Callers that cannot supply a
        name leave it at "unknown" - an honest value, unlike a hashed id.
        """
        with self._lock:
            self._org_id = org_id
            self._pipeline_id = pipeline_id
            if pipeline_name:
                self._pipeline_name = pipeline_name

    # ------------------------------------------------------------------
    # Run root span (deterministic trace id, FAR-198)
    # ------------------------------------------------------------------

    def start_run_root(self, thread_id: str) -> Span:
        """Seed the run's deterministic OTel trace id via a root span.

        Creates a ``modulo.pipeline.run`` span whose SpanContext carries the
        deterministic trace id derived from *thread_id* and stores it as the
        bridge's root span, so every span the bridge creates during the run
        inherits it. Returns the root span; the caller should attach
        ``set_span_in_context(root)`` for the duration of the run and always
        call :meth:`end_run_root` in a ``finally``.
        """
        trace_id = trace_id_int_for_thread(thread_id)
        parent = set_span_in_context(
            NonRecordingSpan(
                SpanContext(
                    trace_id=trace_id,
                    span_id=self._new_span_id(),
                    is_remote=False,
                    # ``TraceFlags(SAMPLED)`` (not the bare int constant) so the
                    # value carries the ``sampled`` property the SDK sampler reads.
                    trace_flags=TraceFlags(TraceFlags.SAMPLED),
                )
            )
        )
        root = self._tracer.start_span(
            "modulo.pipeline.run",
            context=parent,
            attributes={"modulo.run.thread_id": thread_id},
        )
        self._root_span = root
        # FAR-2704: the run root span is the only place the bridge can observe
        # end-to-end run duration, run count and the active-runs level. A new
        # run means a new outermost chain span (relevant when one executor
        # instance handles execute() and a later resume()).
        with self._lock:
            self._root_chain_seen = False
        self._run_started_at = time.monotonic()
        run_started(pipeline_name=self._pipeline_name)
        return root

    def end_run_root(self, status: str | None = None) -> None:
        """End the run root span started by :meth:`start_run_root` (if any).

        ``status`` is the committed terminal run status when the executor has
        it. Supplying it avoids deriving the run-success SLI from callback
        errors (which misses runs with no ``thread_id`` and can disagree with
        the authoritative terminal row).
        """
        root, self._root_span = self._root_span, None
        if root is None:
            return
        # Only a TERMINAL status counts a run for the SLO. A run that parks at a
        # HITL gate (``awaiting_human``) has not terminated: counting it here
        # would add one "error" sample every time a gate fires. It is counted
        # when the resumed execution reaches its terminal status instead.
        if status is not None and is_terminal_run_status(status) and self._run_started_at is not None:
            duration = time.monotonic() - self._run_started_at
            self._run_started_at = None
            record_pipeline_run(
                pipeline_name=self._pipeline_name,
                status=normalize_run_outcome(status),
                duration_seconds=duration,
            )
        run_finished(pipeline_name=self._pipeline_name)
        try:
            root.set_status(Status(StatusCode.OK))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to set status on run root span")
        try:
            root.end()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to end run root span")

    @staticmethod
    def _new_span_id() -> int:
        """Random 8-byte span id as an int (the OTel SpanContext type).

        Uses ``secrets`` because span ids must be unpredictable: a guessable
        span id lets a caller forge/collide trace ids and break the OTel
        trace-correlation invariant (B311).
        """
        return secrets.randbits(64)

    def span_id_for_run(self, run_id: Any) -> str | None:
        """Return the 16-hex span id for a LangChain run_id, or ``None``.

        Reads the live span when still open, else the id recorded at span
        start — so it works even after ``on_chain_end`` has ended the span.
        """
        key = str(run_id)
        with self._lock:
            span = self._spans.get(key)
            if span is not None:
                return f"{span.get_span_context().span_id:016x}"
            return self._span_ids.get(key)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _parent_context(self, parent_run_id: UUID | None) -> Context | None:
        """Resolve the new span's parent context.

        An explicit LangGraph parent span wins; otherwise the run root span
        provides the run's deterministic trace id (FAR-198). MUST be called
        while holding ``self._lock`` (it reads the live span maps).
        """
        ctx: Context | None = None
        if parent_run_id is not None:
            parent = self._spans.get(str(parent_run_id))
            if parent is not None:
                ctx = set_span_in_context(parent)
        if ctx is None and self._root_span is not None:
            # No LangGraph parent — inherit the run's deterministic trace id
            # from the run root span (FAR-198).
            ctx = set_span_in_context(self._root_span)
        return ctx

    def _finalize_stale_span(self, existing: Span, run_id: UUID) -> None:
        """Set OK status + end a superseded span for *run_id* (best-effort)."""
        try:
            existing.set_status(Status(StatusCode.OK))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to finalize stale span %s", run_id)
        try:
            existing.end()
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to end stale span %s", run_id)

    def _span_attributes(
        self,
        attributes: dict[str, str | int | float | bool] | None,
        org_id: str | None,
        pipeline_id: str | None,
    ) -> dict[str, str | int | float | bool]:
        """Merge the caller's attributes with anonymised identity stamps.

        Organisation and pipeline ids are truncated SHA-256 hashes so that
        spans are correlate-able within a single export batch but cannot be
        linked back to a specific instance — matching the consent copy
        ("cannot be linked to your instance").
        """
        attrs = dict(attributes or {})
        anon_org = _anonymise_id(org_id)
        if anon_org is not None:
            attrs["organisation_id"] = anon_org
        anon_pipeline = _anonymise_id(pipeline_id)
        if anon_pipeline is not None:
            attrs["pipeline_id"] = anon_pipeline
        return attrs

    def _start_span(
        self,
        name: str,
        run_id: UUID,
        parent_run_id: UUID | None,
        attributes: dict[str, str | int | float | bool] | None = None,
        tags: list[str] | None = None,
    ) -> None:
        with self._lock:
            ctx = self._parent_context(parent_run_id)
            existing = self._spans.pop(str(run_id), None)
            # A superseded span's bookkeeping must go too: if finalising it
            # raises CancelledError, this start never replaces the entries and
            # they would leak for the rest of the bridge's life.
            self._span_started_at.pop(str(run_id), None)
            self._span_names.pop(str(run_id), None)
            self._span_is_root_chain.pop(str(run_id), None)
            org_id = self._org_id
            pipeline_id = self._pipeline_id
        if existing is not None:
            self._finalize_stale_span(existing, run_id)

        attrs = self._span_attributes(attributes, org_id, pipeline_id)
        span = self._tracer.start_span(name, context=ctx, attributes=attrs)
        self._set_tags(span, tags)
        with self._lock:
            self._spans[str(run_id)] = span
            self._span_ids[str(run_id)] = f"{span.get_span_context().span_id:016x}"
            # FAR-2704: start bookkeeping for the node-duration metric. The
            # FIRST chain span this bridge sees is the graph invocation - that
            # one is the run, not a node; every later chain span is a node.
            is_root_chain = name.startswith("langgraph.chain.") and not self._root_chain_seen
            if name.startswith("langgraph.chain."):
                self._root_chain_seen = True
            self._span_started_at[str(run_id)] = time.monotonic()
            self._span_names[str(run_id)] = name
            self._span_is_root_chain[str(run_id)] = is_root_chain

    def _end_span(self, run_id: UUID, *, error: BaseException | None = None) -> None:
        with self._lock:
            key = str(run_id)
            span = self._spans.pop(key, None)
            started_at = self._span_started_at.pop(key, None)
            span_name = self._span_names.pop(key, None)
            is_root_chain = self._span_is_root_chain.pop(key, False)
        if started_at is not None and span_name and span_name.startswith("langgraph.chain.") and not is_root_chain:
            # LangGraph chain callbacks are the graph/node execution spans; map
            # them onto the dashboard's span_name="node.execute" contract.
            # The outermost chain is the run root, not a node.
            record_node_duration(
                pipeline_name=self._pipeline_name,
                node_name=span_name[len("langgraph.chain.") :] or "unknown",
                duration_seconds=time.monotonic() - started_at,
            )
        if span is None:
            _log.warning("No active span found for run_id %s", run_id)
            return
        try:
            if error is not None:
                # Export only the error category (exception class name) — never
                # raw exception text or stack traces (consent copy: "Error
                # category frequencies (no error messages or stack traces)").
                # The full detail stays in local-only log sinks.
                span.set_status(Status(StatusCode.ERROR, _error_category_for_export(error)))
            else:
                span.set_status(Status(StatusCode.OK))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to finalize span %s", run_id)
        finally:
            try:
                span.end()
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("Failed to end span %s", run_id)

    @staticmethod
    def _serialized_name(serialized: dict[str, Any] | None) -> str:
        if not serialized:
            return "unknown"
        # LangChain serialized dicts may use "name" or the last element of "id"
        name = serialized.get("name")
        if name is not None and name != "":
            return str(name)
        id_path = serialized.get("id")
        if id_path and isinstance(id_path, list):
            return str(id_path[-1])
        return "unknown"

    @staticmethod
    def _set_tags(span: Span, tags: list[str] | None) -> None:
        if tags:
            span.set_attribute("langgraph.tags", tags)

    @staticmethod
    def _record_token_usage(span: Span, llm_output: dict[str, Any] | None) -> None:
        if not llm_output:
            return
        usage = llm_output.get("token_usage") or {}
        if not isinstance(usage, dict):
            return
        for attr, key in (
            ("langgraph.llm.prompt_tokens", "prompt_tokens"),
            ("langgraph.llm.completion_tokens", "completion_tokens"),
            ("langgraph.llm.total_tokens", "total_tokens"),
        ):
            val = usage.get(key)
            if isinstance(val, int):
                span.set_attribute(attr, val)

    def _record_llm_token_metric(self, llm_output: dict[str, Any] | None, span_name: str | None) -> None:
        """Record ``modulo_llm_tokens_total`` from a finished LLM span (FAR-2704).

        The dashboard groups by ``cost_org_id`` / ``cost_pipeline_id`` /
        ``cost_model_id``. The two ids are the SAME truncated SHA-256 values the
        span attributes carry (``_anonymise_id``), never the raw UUIDs: metric
        label values are exported exactly like span attributes, so a raw tenant
        id would both contradict the "cannot be linked to your instance"
        consent copy and create unbounded cardinality in Prometheus. The model
        id is the span-name suffix (a model name, not a credential).
        Pricing (``modulo_cost_usd_total``) needs the cost controller's pricing
        table and is emitted there.
        """
        if not llm_output:
            return
        usage = llm_output.get("token_usage") or {}
        if not isinstance(usage, dict):
            return
        model = "unknown"
        if span_name and span_name.startswith("langgraph.llm."):
            model = span_name[len("langgraph.llm.") :] or "unknown"
        common = {
            "cost_org_id": _anonymise_id(self._org_id) or "unknown",
            "cost_pipeline_id": _anonymise_id(self._pipeline_id) or "unknown",
            "cost_model_id": model,
        }
        prompt_tokens = usage.get("prompt_tokens")
        if isinstance(prompt_tokens, int):
            record_llm_tokens(llm_type="input", tokens=prompt_tokens, **common)
        completion_tokens = usage.get("completion_tokens")
        if isinstance(completion_tokens, int):
            record_llm_tokens(llm_type="output", tokens=completion_tokens, **common)

    # ------------------------------------------------------------------
    # Chain (graph / node) callbacks
    # ------------------------------------------------------------------

    def on_chain_start(
        self,
        serialized: dict[str, Any],
        inputs: dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> Any:
        name = self._serialized_name(serialized)
        self._start_span(
            f"langgraph.chain.{name}",
            run_id,
            parent_run_id,
            {"langgraph.chain.name": name},
            tags=tags,
        )

    def on_chain_end(
        self,
        outputs: dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._end_span(run_id)

    def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        _parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._end_span(run_id, error=error)

    # ------------------------------------------------------------------
    # LLM callbacks
    # ------------------------------------------------------------------

    def on_llm_start(
        self,
        serialized: dict[str, Any] | None,
        prompts: list[str],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        _metadata: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> None:
        name = self._serialized_name(serialized)
        self._start_span(
            f"langgraph.llm.{name}",
            run_id,
            parent_run_id,
            {
                "langgraph.llm.name": name,
                "langgraph.llm.prompt_count": len(prompts),
            },
            tags=tags,
        )

    def _finalize_llm_span(
        self,
        run_id: UUID,
        llm_output: dict[str, Any] | None,
    ) -> None:
        with self._lock:
            key = str(run_id)
            span = self._spans.pop(key, None)
            span_name = self._span_names.pop(key, None)
            self._span_started_at.pop(key, None)
            self._span_is_root_chain.pop(key, None)
        if span is None:
            _log.warning("No active span found for run_id %s", run_id)
            return
        self._record_token_usage(span, llm_output)
        self._record_llm_token_metric(llm_output, span_name)
        try:
            span.set_status(Status(StatusCode.OK))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("Failed to set status on LLM span %s", run_id)
        finally:
            try:
                span.end()
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("Failed to end LLM span %s", run_id)

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        _parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._finalize_llm_span(run_id, response.llm_output)

    def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        _parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._end_span(run_id, error=error)

    # ------------------------------------------------------------------
    # Chat model callbacks (used by BaseChatModel — all production backends)
    # ------------------------------------------------------------------
    # BaseChatModel subclasses fire on_chat_model_start/end/error rather than
    # on_llm_start/end/error.  These handlers mirror the LLM ones so that
    # Anthropic, OpenAI, and Ollama backends produce OTel spans.

    def on_chat_model_start(
        self,
        serialized: dict[str, Any] | None,
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        _metadata: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> None:
        name = self._serialized_name(serialized)
        msg_count = sum(len(msgs) for msgs in messages) if messages else 0
        self._start_span(
            f"langgraph.llm.{name}",
            run_id,
            parent_run_id,
            {
                "langgraph.llm.name": name,
                "langgraph.llm.message_count": msg_count,
            },
            tags=tags,
        )

    def on_chat_model_end(
        self,
        response: ChatResult,
        *,
        run_id: UUID,
        _parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._finalize_llm_span(run_id, response.llm_output)

    def on_chat_model_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        _parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._end_span(run_id, error=error)

    # ------------------------------------------------------------------
    # Tool callbacks
    # ------------------------------------------------------------------

    def on_tool_start(
        self,
        serialized: dict[str, Any],
        input_str: str,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> Any:
        name = self._serialized_name(serialized)
        self._start_span(
            f"langgraph.tool.{name}",
            run_id,
            parent_run_id,
            {"langgraph.tool.name": name},
            tags=tags,
        )

    def on_tool_end(
        self,
        output: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._end_span(run_id)

    def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        _parent_run_id: UUID | None = None,
        **_kwargs: Any,
    ) -> None:
        self._end_span(run_id, error=error)
