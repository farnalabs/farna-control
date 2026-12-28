"""Connector node-run lifecycle seam extracted from :mod:`node_runner` FAR-3163.

Moved verbatim from :mod:`node_runner` (slice 5 of the decomposition campaign):
the cluster that DISPATCHES and EXECUTES a connector node's call and INTERPRETS
its result for engine state. It holds:

* the connector run-context builder (:func:`_connector_inputs`) and the
  scope/resolve gate (:func:`_enforce_connector_scope`,
  :func:`_resolve_binding_connector`, :func:`_connector_resolve_or_error`);
* the operation-leg router (:func:`_run_connector_action`) - ``dispatch`` ->
  the named CI-runner method, ``write`` -> ``ConnectorPayload`` /
  ``connector.write``, everything else -> ``ConnectorQuery`` / ``connector.query``
  - and the CI-runner dispatch helpers;
* the FAR-1141 ``await_completion`` poll loop and its transient-vs-permanent
  fault classification, the ADR-042 status-outcome mapping, and the witness
  provenance stamp / failure envelope;
* the FAR-418 secret-output guard and the dispatch/wait config validator.

No behaviour change: this is a pure move. The ``allowed_operations`` /
operation-ACL enforcement is NOT here - it stays in the connector hub's traced
wrapper (:class:`farna.connectors.base.ConnectorACL`); this module only routes
the DECLARED operation to the matching connector method, exactly as before.

Dependency direction: this module imports only ``farna.core`` boundaries
(:mod:`node_runner_common`, :mod:`node_output_split`, :mod:`farna.core.provenance`,
:mod:`error_codes`) and never from :mod:`node_runner` - that would reintroduce
the cycle this extraction exists to remove. ``node_runner`` re-imports and
re-exports every name here, so its intra-module references and the test
monkeypatch strings that target ``...node_runner.<name>`` keep resolving for
every call site that lives in ``node_runner`` itself.
"""

import asyncio
from collections.abc import Callable
from dataclasses import asdict as _dc_asdict
from dataclasses import is_dataclass as _dc_is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import PurePath
from typing import Any, cast
from uuid import UUID

import httpx

from farna.core.node_output_split import DISPATCH_PROVENANCE_FIELDS
from farna.core.pipeline_engine.error_codes import _CODE_CONNECTOR_AIR_GAP_REFUSED
from farna.core.pipeline_engine.node_runner_common import _log
from farna.core.provenance import (
    DISPATCH_DATUM_PROVENANCE,
    PROVENANCE_KEY,
    WITNESSED_VIA_KEY,
)


class DispatchWaitTimeoutError(Exception):
    """A ``dispatch`` node's ``await_completion`` window expired FAR-1141.

    Raised when the node fired ``trigger_run`` ONCE and the customer's
    substrate never reported a TERMINAL run status (``success`` / ``failure`` /
    ``cancelled`` / ``timed_out``) within ``wait_timeout``. TERMINAL and never
    retried by design: the external job already exists, so re-running the node
    would fire a SECOND job on the customer's substrate. Maps to the
    never-retryable ``dispatch.wait_timeout`` code via the executor's generic
    catch (``type(exc).__name__``) -> ``LEGACY_ALIASES``.

    Deliberately a plain ``Exception``: it must NOT be a
    ``SandboxNodeFailedError`` / ``ScriptModeError`` subclass — those families
    carry retry semantics the executor's transient-failure machinery would act
    on, and the two retryability classes must stay disjoint.
    """

    error_code: str = "dispatch.wait_timeout"


def _resolve_binding_connector(
    binding: dict[str, Any],
    node_id: str,
    *,
    allowed_connectors: list[str] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """Resolve a bound connector instance for *node_id*.

    Returns ``(connector, None)`` on success, or ``(None, error_artifact)``
    when the hub is unavailable, the instance id is missing, the connector
    is outside the node's ``capability_scope.allowed_connectors``, or the
    connector cannot be resolved — the error artifact is already enveloped.

    FAR-418: when *allowed_connectors* is set, a bound connector excluded by
    the scope fails FAST with a typed, logged, metric-emitting
    ``ScopeViolationError`` (never silently). Absent = unrestricted.
    """
    from farna.core.capability_scope import (
        ScopeViolationError,
        is_connector_allowed,
        record_scope_violation,
    )
    from farna.core.pipeline_engine.decorator import get_connector_hub

    hub = get_connector_hub()
    if hub is None:
        return (
            None,
            {"artifacts": [{"node_id": node_id, "status": "executed", "output": {"note": "no connector hub"}}]},
        )

    instance_id_str = binding.get("instance_id")
    if not instance_id_str:
        return None, {"artifacts": [{"node_id": node_id, "status": "failed", "error": "no connector instance_id"}]}

    import uuid as _uuid

    instance_uuid = _uuid.UUID(str(instance_id_str))

    # FAR-418: deny-by-default within the node's connector scope.
    connector_type: str = binding.get("type", "")
    if not is_connector_allowed(
        connector_instance_id=instance_uuid,
        connector_type=connector_type,
        allowed_connectors=allowed_connectors,
    ):
        target = connector_type or str(instance_uuid)
        scope_err = ScopeViolationError(node_id=node_id, target=target, kind="connector")
        record_scope_violation(node_id=node_id, target=target, kind="connector")
        _log.error("scope.violation node=%s connector=%s", node_id, target)
        return None, {"artifacts": [{"node_id": node_id, "status": "failed", "error": str(scope_err)}]}

    try:
        connector = hub.get(instance_uuid)
    except Exception as _conn_exc:
        # FAR-2978: an air-gap refusal is a typed config fault, so the failure
        # envelope carries its taxonomy code at both the artifact and the
        # envelope level (the executor reads the former, and a caller that
        # returns the node result verbatim surfaces the latter). Every other
        # hub error keeps the pre-existing generic "connector error: ..." shape
        # with NO error_code.
        from farna.core.connector_hub import AirGapConnectorRefusedError

        artifact: dict[str, Any] = {
            "node_id": node_id,
            "status": "failed",
            "error": f"connector error: {_conn_exc}",
        }
        envelope: dict[str, Any] = {"artifacts": [artifact]}
        if isinstance(_conn_exc, AirGapConnectorRefusedError):
            artifact["error_code"] = _CODE_CONNECTOR_AIR_GAP_REFUSED
            envelope["error_code"] = _CODE_CONNECTOR_AIR_GAP_REFUSED
        return None, envelope
    return connector, None


def _connector_inputs(binding: dict[str, Any], state: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Merge run input into the connector filters/data and return (resource, filters, data).

    Run input keys slot into ``filters`` by default and into ``data`` only
    when the binding already carries them; a shell connector without a
    ``provider_ref`` defaults to ``"/"``.

    An explicit ``null`` is treated exactly like an absent key. A stored graph
    can carry ``"resource": null`` / ``"filters": null`` (a binding written
    before the model defaulted them, or a hand-written/legacy graph), and
    ``dict(None)`` raises ``TypeError`` on the only run path — so every read is
    coerced with ``or`` rather than a ``.get(key, default)`` that only covers an
    ABSENT key. One consequence worth knowing: the same ``or`` guard also
    treats an explicitly EMPTY ``resource`` string as unset and falls back to
    ``"command"``, which differs from the pre-FAR-2089 behaviour that preserved
    ``""``.
    """
    run_context = state.get("run_context") or {}
    raw_input = run_context.get("input", {})
    # FAR-2089: a persisted ``None`` (older graph writes emitted explicit nulls
    # for the optional inputs) must fall back to the documented defaults rather
    # than reaching the connector as ``None`` — ``dict(None)`` raises TypeError
    # and ``resource=None`` bypasses the "command" default.
    resource: str = binding.get("resource") or "command"
    filters = dict(binding.get("filters") or {})
    data = dict(binding.get("data") or {})
    if isinstance(raw_input, dict):
        filters.update({k: v for k, v in raw_input.items() if k not in data})
        data.update({k: v for k, v in raw_input.items() if k not in filters})

    # Ensure provider_ref for shell connectors
    if "provider_ref" not in filters and "provider_ref" not in data:
        filters["provider_ref"] = "/"
    return resource, filters, data


def _enforce_connector_scope(
    binding: dict[str, Any],
    node_id: str,
    connector_type: str,
    allowed_connectors: list[str] | None,
) -> dict[str, Any] | None:
    """FAR-418 deny-by-default scope gate for a connector node.

    Fires BEFORE the connector is resolved from the hub, so a node that targets
    a connector excluded by its ``capability_scope`` never decrypts or touches
    the connection (fail-fast with a typed, logged, metric-emitting
    ``ScopeViolationError``). The hub is only consulted for in-scope connectors.
    Returns a failed-artifact dict on violation, else ``None``.
    """
    from farna.core.capability_scope import (
        ScopeViolationError,
        is_connector_allowed,
        record_scope_violation,
    )

    instance_id_str = binding.get("instance_id")
    if not instance_id_str:
        return None
    import uuid as _uuid

    instance_uuid = _uuid.UUID(str(instance_id_str))
    if is_connector_allowed(
        connector_instance_id=instance_uuid,
        connector_type=connector_type,
        allowed_connectors=allowed_connectors,
    ):
        return None
    target = connector_type or str(instance_uuid)
    scope_err = ScopeViolationError(node_id=node_id, target=target, kind="connector")
    record_scope_violation(node_id=node_id, target=target, kind="connector")
    _log.error("scope.violation node=%s connector=%s", node_id, target)
    return {"artifacts": [{"node_id": node_id, "status": "failed", "error": str(scope_err)}]}


#: FAR-1141: the CI-runner methods a ``dispatch`` connector operation may route
#: to (the ``CIRunnerBase`` capability contract). An unknown selector RAISES —
#: it must never fall through to ``query``.
_DISPATCH_ACTIONS: frozenset[str] = frozenset(
    {
        "trigger_run",
        "get_run_status",
        "get_run_logs",
        "list_runs",
    },
)


def _dispatch_arg(
    filters: dict[str, Any],
    data: dict[str, Any],
    key: str,
    default: Any = None,
) -> Any:
    """Resolve a dispatch argument from the binding input FAR-1141.

    ``data`` wins over ``filters`` (the binding's explicit payload slots first,
    the run-input-merged filters second); an absent/None key yields *default*.
    """
    if data.get(key) is not None:
        return data[key]
    if filters.get(key) is not None:
        return filters[key]
    return default


def _dispatch_result_to_state(value: Any) -> Any:
    """Convert a connector action result into plain, JSON-safe state values.

    FAR-1141 / FAR-3489: ``dataclasses.asdict`` recurses ``CIRun`` / ``CIRunLog``
    / ``ConnectorResult`` into dicts but leaves leaf values that ``json.dumps``
    cannot encode. Normalise every such leaf so run state stays
    JSON-serialisable: enum members -> their value (``CIRunStatus`` is a
    StrEnum), ``datetime`` / ``date`` -> ISO-8601 string, ``UUID`` / ``Path`` /
    ``Decimal`` -> ``str``, sets / tuples -> list. Never raises.
    """
    if _dc_is_dataclass(value) and not isinstance(value, type):
        return _dispatch_result_to_state(_dc_asdict(value))
    if isinstance(value, dict):
        return {key: _dispatch_result_to_state(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_dispatch_result_to_state(item) for item in value]
    if isinstance(value, Enum):
        return _dispatch_result_to_state(value.value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, PurePath):
        return value.as_posix()
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    return value


# --- FAR-1141 slice 2: dispatch await-completion (wait) semantics -----------

#: Internal poll interval for a ``dispatch`` node's ``await_completion`` loop.
#: Module-level (never inlined) so tests patch it to a sub-millisecond value
#: instead of sleeping in wall-clock time. This bounds the SLEEP between two
#: polls — never the status call itself (see
#: :data:`_DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS`).
_DISPATCH_WAIT_POLL_INTERVAL_SECONDS = 2.0

#: Per-CALL budget for ONE ``get_run_status`` poll inside the wait loop.
#:
#: Deliberately separate from :data:`_DISPATCH_WAIT_POLL_INTERVAL_SECONDS`:
#: the interval is how long the loop SLEEPS between polls, while this caps how
#: long a single status call may run. The value is the HTTP client timeout the
#: CI connectors themselves configure (``httpx`` ``timeout=30`` in
#: ``connectors/ci_runner/github_actions.py`` et al.), so a status call that is
#: slow but within its own client's contract is given its full budget instead
#: of being cancelled at ~2 s. Capping the call at the poll interval made every
#: slower call time out, each cancellation counted as a consecutive poll error,
#: and the wait failed after N attempts while the external job was still
#: running. Clamped by the remaining window at the call site, so the deadline
#: still wins every race.
_DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS = 30.0

#: ``wait_timeout`` used when ``await_completion`` is set and the node declares
#: none. Documented default: 300 s.
_DISPATCH_WAIT_TIMEOUT_DEFAULT_SECONDS = 300.0

#: Hard maximum for ``wait_timeout`` — one hour. Larger values are rejected at
#: save time (``api/routes/pipelines.py``) AND at graph build below, so a
#: hand-written graph can never park a run slot for longer than an hour.
_DISPATCH_WAIT_TIMEOUT_MAX_SECONDS = 3600.0

#: Head-room kept between the effective wait and the node's own
#: ``timeout_seconds``. ``cancellable_node`` wraps the node in
#: ``asyncio.wait_for``; without this margin the node deadline would win the
#: race and surface a generic ``TimeoutError`` (``node.timeout``) instead of the
#: typed ``dispatch.wait_timeout``.
_DISPATCH_WAIT_NODE_MARGIN_SECONDS = 1.0

#: FAR-1141 (MAJOR 5): the FLOOR of consecutive ``get_run_status`` failures
#: tolerated inside one wait window before the LAST error is re-raised. A single
#: transient poll failure (429 / 5xx / network blip) used to abort the whole
#: wait through the generic connector-failure path, leaving the already-fired
#: external job running while the run reported a misleading failure — so a poll
#: error is now retried inside the window with a bounded backoff. Only faults
#: classified transient by :func:`_is_transient_dispatch_poll_error` ever reach
#: this counter; a permanent one (ACL denial / contract ``ValueError`` / 4xx)
#: propagates immediately instead.
#:
#: It is a FLOOR, not the whole budget: :func:`_dispatch_poll_error_budget`
#: scales the tolerance with the window still remaining FAR-1141 FIX 4, so a
#: short window behaves exactly as before and a 1-hour wait survives a 60 s
#: rate-limit window. The scaled cap keeps a genuinely dead / permanently-broken
#: status endpoint from spinning for the whole window: past it the fault
#: surfaces AS ITSELF (a loud connector failure), not as a wait timeout that
#: would blame the substrate.
_DISPATCH_WAIT_MAX_CONSECUTIVE_POLL_ERRORS = 8

#: FAR-1141 FIX 4: seconds of remaining wait window that buy ONE extra
#: tolerated consecutive poll failure on top of
#: :data:`_DISPATCH_WAIT_MAX_CONSECUTIVE_POLL_ERRORS`. Chosen so a 60 s
#: rate-limit window (~30 polls at the 2 s interval) fits comfortably inside a
#: long wait's budget, while the budget at the 3600 s maximum (68 failures)
#: still keeps a fast-failing dead endpoint surfacing as itself in ~2 minutes
#: and a slow-failing one well before the window closes.
_DISPATCH_POLL_ERROR_BUDGET_SECONDS = 60.0

#: FAR-1141 FIX 4: upper clamp on a provider's ``Retry-After``. Honouring the
#: header is what makes the loop back off instead of hammering a rate limiter;
#: the clamp keeps a broken/hostile header from parking a run slot for longer
#: than five minutes. The remaining window always clamps it further.
_DISPATCH_WAIT_RETRY_AFTER_MAX_SECONDS = 300.0

#: FAR-1141 / ADR-042 mapping-table artefact: substrate ``CIRunStatus`` code ->
#: dispatch-node outcome.
#:
#: Keys are the substrate codes VERBATIM, exactly as published by
#: ``farna.connectors.base.CIRunStatus`` (``pending``, ``queued``,
#: ``in_progress``, ``success``, ``failure``, ``cancelled``, ``timed_out``,
#: ``unknown``). Values:
#:
#: * ``"poll"``      - NOT terminal: keep polling until the window expires.
#: * ``"completed"`` - terminal success: the node completes and the code is
#:   preserved verbatim in the output as ``substrate_status``.
#: * ``"failed"``    - terminal failure: the node returns a FAILED artifact
#:   envelope whose ``error`` is the code VERBATIM (``"failure"`` /
#:   ``"cancelled"`` / ``"timed_out"``) and whose output carries
#:   ``substrate_status``. Returned, never raised, so the graph's own error
#:   routing applies - consistent with every other connector-node failure
#:   envelope.
#:
#: A status absent from this table is a connector contract breach -> RAISE
#: (loud), never a silent "keep polling" default.
DISPATCH_STATUS_OUTCOME_MAP: dict[str, str] = {
    "pending": "poll",
    "queued": "poll",
    "in_progress": "poll",
    "unknown": "poll",
    "success": "completed",
    "failure": "failed",
    "cancelled": "failed",
    "timed_out": "failed",
}


def _is_transient_dispatch_poll_error(exc: BaseException) -> bool:
    """FAR-1141 iteration 2: is this ``get_run_status`` fault worth RETRYING?

    Minimal transient-vs-permanent split for the await-completion poll loop:

    * **Transient** (retry inside the window): a timeout — the loop's own
      per-call cap or the connector's — an HTTP **429 / 5xx**, or a
      transport/connection failure. These are the faults a second poll can
      plausibly survive, and the external job is already fired, so abandoning
      the observation would misreport a run that is still going.
    * **Permanent** (propagate immediately, as itself): everything else — the
      ACL's :class:`~farna.connectors.base.ConnectorPermissionError`, a
      connector's fail-loud ``ValueError`` (including Jenkins' intentional
      queue-404), an HTTP **4xx**, and any error we cannot classify. Retrying
      these cannot succeed, and the old blanket ``except Exception`` not only
      retried them N times, it then re-raised the wait window's
      ``dispatch.wait_timeout`` over the top — an ACL denial or a contract
      breach reported as a substrate-side timeout.

    HTTP faults are frequently WRAPPED by the connectors (``raise ValueError(...)
    from httpx.HTTPStatusError``), so the ``__cause__`` / ``__context__`` chain
    is walked: the first member of the chain that this function can classify
    decides, and an unclassifiable member (``ValueError``, ``RuntimeError``, ...)
    never makes a fault transient. ``asyncio.CancelledError`` is a
    ``BaseException`` and never reaches here (it propagates untouched).
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            # asyncio.wait_for's own cancellation (3.11+: asyncio.TimeoutError
            # IS the builtin) and any connector-side timeout.
            return True
        if isinstance(current, httpx.HTTPStatusError):
            status = current.response.status_code
            return status == 429 or status >= 500
        if isinstance(current, httpx.TransportError | ConnectionError):
            # connect/read/write/pool timeouts, DNS and socket failures.
            return True
        current = current.__cause__ or current.__context__
    return False


def _dispatch_poll_error_budget(remaining: float) -> int:
    """Consecutive transient poll failures tolerated for *remaining* seconds.

    FAR-1141 iteration 2 (FIX 4): the tolerance used to be a fixed COUNT, so a
    ~8-attempt cap was ~16 s of slack whether ``wait_timeout`` was the 300 s
    default or the 3600 s maximum. A single 60 s rate-limit window (a 429 with
    ``Retry-After``) on a long wait therefore aborted a run whose external job
    was still going.

    The budget is now time-scaled: a documented FLOOR (the original count, so a
    short window behaves exactly as before) plus one further tolerated failure
    per :data:`_DISPATCH_POLL_ERROR_BUDGET_SECONDS` of window left. The bound
    stays relative to ``remaining``, so the cap cannot be outlived: even at the
    3600 s maximum the budget is 68 failures, and a permanently-dead endpoint
    that fails FAST still surfaces as itself after ~2 minutes of a 1-hour window
    rather than spinning it, while one that fails SLOW (the 30 s per-call cap)
    still surfaces as itself well before the window closes.
    """
    if remaining <= 0:
        return _DISPATCH_WAIT_MAX_CONSECUTIVE_POLL_ERRORS
    return _DISPATCH_WAIT_MAX_CONSECUTIVE_POLL_ERRORS + int(
        remaining // _DISPATCH_POLL_ERROR_BUDGET_SECONDS,
    )


def _transient_poll_retry_after(exc: BaseException) -> float | None:
    """Seconds a transient HTTP fault's ``Retry-After`` header asks us to wait.

    FAR-1141 iteration 2 (FIX 4): the poll loop slept a flat
    :data:`_DISPATCH_WAIT_POLL_INTERVAL_SECONDS` between retries, so it hammered
    a rate limiter that had just said "back off" — burning the consecutive-error
    budget in seconds and turning a polite 60 s window into an aborted wait.

    Walks the same ``__cause__`` / ``__context__`` chain the transient classifier
    walks (connectors wrap HTTP faults in ``ValueError``). Only the delta-seconds
    form is honoured — an HTTP-date form is undecidable without a clock
    comparison and returns ``None`` (the flat interval then applies, which is
    the pre-fix behaviour). The value is clamped to
    :data:`_DISPATCH_WAIT_RETRY_AFTER_MAX_SECONDS` so a hostile or broken header
    cannot park a run slot; the caller additionally clamps to the remaining
    window.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            raw = current.response.headers.get("Retry-After")
            if not raw:
                return None
            try:
                seconds = float(raw)
            except ValueError:
                return None  # HTTP-date form: not honoured, documented above.
            if seconds <= 0:
                return None
            return min(seconds, _DISPATCH_WAIT_RETRY_AFTER_MAX_SECONDS)
        current = current.__cause__ or current.__context__
    return None


def _resolve_dispatch_wait_timeout(
    configured: Any,
    node_timeout: float | None,
    node_id: str,
) -> float:
    """Effective ``await_completion`` window for one dispatch node FAR-1141.

    Validates the configured value (a number ``> 0`` and ``<=`` the documented
    3600 s maximum) — a hand-written graph that bypasses the API validator fails
    LOUD at graph build, never silently at run time. ``None`` resolves to the
    documented 300 s default. The result is then capped just below the node's
    own ``timeout_seconds`` so the typed ``dispatch.wait_timeout`` (not the
    generic node deadline) is what fires.
    """
    if configured is None:
        wait = _DISPATCH_WAIT_TIMEOUT_DEFAULT_SECONDS
    else:
        if isinstance(configured, bool) or not isinstance(configured, int | float):
            raise ValueError(f"dispatch node {node_id}: wait_timeout must be a number, got {configured!r}")
        wait = float(configured)
        if not 0 < wait <= _DISPATCH_WAIT_TIMEOUT_MAX_SECONDS:
            raise ValueError(f"dispatch node {node_id}: wait_timeout must be > 0 and <= {_DISPATCH_WAIT_TIMEOUT_MAX_SECONDS:.0f} seconds, got {wait!r}")
    if node_timeout is not None and (node_timeout - _DISPATCH_WAIT_NODE_MARGIN_SECONDS) > 0:
        wait = min(wait, node_timeout - _DISPATCH_WAIT_NODE_MARGIN_SECONDS)
    return wait


async def _await_dispatch_terminal(
    connector: Any,
    job_ref: Any,
    *,
    wait_timeout: float,
) -> dict[str, Any]:
    """Poll ``get_run_status`` until the substrate reports a TERMINAL status.

    FAR-1141: the job is fired EXACTLY ONCE by the caller — this loop only
    OBSERVES it. Bounded by *wait_timeout* on a monotonic clock, and the window
    is enforced on THREE sides so the typed :class:`DispatchWaitTimeoutError`
    always wins the race against the node's own ``asyncio.wait_for``:

    * the deadline is checked BEFORE every poll (checking only after a poll let
      the loop fire one extra poll past the window);
    * each poll call is bounded by ``min(_DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS,
      remaining)`` — its own ~30 s budget (the connectors' HTTP client timeout),
      NOT the poll interval: the interval only bounds the inter-poll SLEEP, so
      a status call slower than ~2 s is no longer cancelled on every attempt
      and counted as a consecutive failure while the job runs;
    * the inter-poll sleep is bounded by the remaining time too.

    Faults are classified (:func:`_is_transient_dispatch_poll_error`), never
    blanket-retried:

    * a **transient** fault (timeout / 429 / 5xx / transport) is RETRIED inside
      the window with a bounded backoff — at most
      :func:`_dispatch_poll_error_budget` consecutive failures, a cap that
      SCALES with the window still remaining rather than a fixed count, so a
      60 s rate-limit window cannot abort a 1-hour wait — instead of aborting
      the wait through the generic connector-failure path (which left the
      already-fired external job running while the run reported a misleading
      failure). A provider's ``Retry-After`` (delta-seconds form) is honoured
      as the backoff, so the loop backs off instead of hammering a rate
      limiter. A persistent transient fault surfaces AS ITSELF once the cap is
      hit — with a non-empty message, even when the fault is a bare
      ``asyncio.TimeoutError`` (whose ``str()`` is ``""``) — never disguised as
      a wait timeout.
    * a **permanent** fault (ACL denial, contract ``ValueError``, HTTP 4xx)
      propagates IMMEDIATELY as itself: not retried, and never relabelled
      ``dispatch.wait_timeout``, because the window ending is not what broke
      the poll.

    ``asyncio.CancelledError`` is a ``BaseException`` and is deliberately NOT
    caught: a run cancel or the node's own deadline stops the wait immediately.
    """
    run_id = str(job_ref.get("id") or "") if isinstance(job_ref, dict) else ""
    if not run_id:
        raise ValueError("dispatch await_completion requires a run id in the trigger_run result")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_timeout
    consecutive_errors = 0
    last_status = "unknown"

    def _timeout_error() -> DispatchWaitTimeoutError:
        return DispatchWaitTimeoutError(
            f"dispatch run {run_id} did not reach a terminal status within {wait_timeout:g}s (last status {last_status!r}) — terminal, never retried: a retry would fire a second external job",
        )

    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise _timeout_error()
        try:
            polled = await asyncio.wait_for(
                connector.get_run_status(run_id=run_id),
                timeout=min(_DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS, remaining),
            )
        except Exception as exc:
            consecutive_errors += 1
            sleep_for = _await_dispatch_poll_error(
                exc,
                run_id=run_id,
                consecutive_errors=consecutive_errors,
                deadline=deadline,
                loop=loop,
                timeout_error=_timeout_error,
            )
            await asyncio.sleep(sleep_for)
            continue
        consecutive_errors = 0
        state = _dispatch_result_to_state(polled)
        last_status, outcome = _dispatch_status_outcome(state, run_id)
        if outcome != "poll":
            # ``_dispatch_status_outcome`` already proved ``state`` is a dict.
            return cast(dict[str, Any], state)
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise _timeout_error()
        await asyncio.sleep(min(_DISPATCH_WAIT_POLL_INTERVAL_SECONDS, remaining))


def _await_dispatch_poll_error(
    exc: Exception,
    *,
    run_id: str,
    consecutive_errors: int,
    deadline: float,
    loop: asyncio.AbstractEventLoop,
    timeout_error: Callable[[], DispatchWaitTimeoutError],
) -> float:
    """Classify a poll fault FAR-1141: raise, or return the bounded retry sleep.

    A PERMANENT fault (ACL denial, contract breach, 4xx) surfaces as itself
    immediately. A transient fault inside the window retries with a time-scaled
    consecutive-error budget and honours the provider's ``Retry-After``; once
    the budget is exceeded (or the window closed) it raises.
    """
    if not _is_transient_dispatch_poll_error(exc):
        # Permanent: an ACL denial, a contract breach or a 4xx. It cannot
        # succeed on a retry and the wait window is not what broke — surface
        # it AS ITSELF, now, never as wait_timeout.
        raise exc
    if loop.time() >= deadline:
        # The window closed on a transient fault: the typed wait timeout is
        # what actually ended the wait (cause chained).
        raise timeout_error() from exc
    # FAR-1141 FIX 4: the tolerance is time-scaled to the window that is
    # actually left, not a fixed count — recomputed on every failure so it
    # shrinks with the deadline instead of outliving it.
    poll_error_budget = _dispatch_poll_error_budget(deadline - loop.time())
    if consecutive_errors > poll_error_budget:
        if not str(exc):
            # A bare asyncio.TimeoutError renders as "" — an empty error tells
            # an operator nothing about which run failed or why, so the cap
            # never lets one escape unwrapped.
            raise TimeoutError(
                f"dispatch get_run_status(run_id={run_id!r}) timed out on {consecutive_errors} consecutive polls (budget {poll_error_budget} for {max(deadline - loop.time(), 0.0):g}s remaining; per-call cap {_DISPATCH_WAIT_POLL_CALL_TIMEOUT_SECONDS:g}s)",
            ) from exc
        raise exc
    _log.warning(
        "dispatch.await_completion.poll_retry run=%s attempt=%s/%s error=%s",
        run_id,
        consecutive_errors,
        poll_error_budget,
        exc,
    )
    # FAR-1141 FIX 4: honour the provider's Retry-After rather than hammering a
    # rate limiter at the flat poll interval (which burned the budget in
    # seconds and turned a 60 s window into an aborted wait). Bounded by the
    # remaining window as every other sleep is.
    retry_after = _transient_poll_retry_after(exc)
    sleep_for = max(_DISPATCH_WAIT_POLL_INTERVAL_SECONDS, retry_after or 0.0)
    return min(sleep_for, max(deadline - loop.time(), 0.0))


def _dispatch_status_outcome(state: Any, run_id: str) -> tuple[str, str]:
    """Validate a polled status and map it to a poll/terminal outcome FAR-1141.

    A non-dict result or an unknown substrate status fails loud — never read a
    status off a contract breach.
    """
    if not isinstance(state, dict):
        # A CI runner's get_run_status contract is a CIRun (-> dict). Fail loud
        # on a contract breach — never read a status off a non-dict.
        raise ValueError(
            f"dispatch get_run_status returned a non-dict result for run {run_id!r}: {type(state).__name__}",
        )
    last_status = str(state.get("status") or "")
    outcome = DISPATCH_STATUS_OUTCOME_MAP.get(last_status)
    if outcome is None:
        raise ValueError(
            f"Unknown substrate status {last_status!r} — expected one of {sorted(DISPATCH_STATUS_OUTCOME_MAP)}",
        )
    return last_status, outcome


def _stamp_dispatch_provenance(result: Any, instance_id: str) -> Any:
    """Stamp FAR-1141 / FAR-1693 provenance onto a dispatch node's output.

    A dispatch node WITNESSES state on the customer's own substrate — it never
    executed anything — so its output carries, all ENGINE-ASSIGNED:

    * ``provenance``             the unified taxonomy class ``reported`` — the
      substrate's datum arrived from an external surface FAR-1693. NEVER
      ``attested``: that would imply the substrate's data is true, which the
      contract forecloses.
    * ``witnessed_via``          the connector instance id it read through —
      the CHANNEL STAMP of the ``reported`` class, not a class of its own.
    * ``execution_identity``     ``"customer_substrate"`` (never ``farna``)
    * ``declared_external_cost`` ``None`` — Farna Control declares NO cost for work it
      did not run
    * ``substrate_status``       the substrate's own status code, verbatim

    EVERY result shape is stamped FAR-1141 MAJOR 6: a dict is stamped in
    place; anything else — ``list_runs`` returns a list — is wrapped in a typed
    ``{"result": ...}`` envelope carrying the same keys. A bare list used to
    pass through unstamped, so a witnessed run list read as an array Farna Control
    produced. The key set is the one
    :data:`farna.core.node_output_split.DISPATCH_PROVENANCE_FIELDS` lifts back
    out on the failed-artifact path, so the two cannot drift.

    Each provenance key is OVERWRITTEN, never merged — a hostile or
    prompt-injected substrate result cannot assert its own class or channel
    (ADR-034's engine-assignment rule). Never raises.
    """
    if isinstance(result, dict):
        stamped = dict(result)
        stamped[PROVENANCE_KEY] = DISPATCH_DATUM_PROVENANCE
        stamped[WITNESSED_VIA_KEY] = instance_id
        stamped["execution_identity"] = "customer_substrate"
        stamped["declared_external_cost"] = None
        if "status" in stamped:
            stamped["substrate_status"] = str(stamped["status"])
        return stamped
    return {
        "result": result,
        PROVENANCE_KEY: DISPATCH_DATUM_PROVENANCE,
        WITNESSED_VIA_KEY: instance_id,
        "execution_identity": "customer_substrate",
        "declared_external_cost": None,
    }


def _dispatch_trigger_failure_envelope(node_id: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """FAILED artifact envelope when *result* carries a terminal-failure status.

    FAR-1141 mapping table (``failure`` / ``cancelled`` / ``timed_out``): the
    artifact's ``error`` is the substrate's terminal code VERBATIM (e.g. the
    literal ``"failure"``) and the stamped output — which carries the witness
    provenance — is preserved as ``output``. Every
    :data:`farna.core.node_output_split.DISPATCH_PROVENANCE_FIELDS` key is ALSO
    lifted to the envelope top level because the failed-connector branch of
    ``node_output_split._split_connector`` drops ``output``; without the lift the
    provenance would never reach run state from this path.

    Returns ``None`` for any other status. Returned, never raised, so the
    graph's own error routing applies — consistent with every other
    connector-node failure envelope.
    """
    status = str(result.get("status") or "")
    if DISPATCH_STATUS_OUTCOME_MAP.get(status) != "failed":
        return None
    envelope: dict[str, Any] = {
        "artifacts": [{"node_id": node_id, "status": "failed", "error": status}],
        "output": result,
    }
    # FAR-1141 (MAJOR 6): lift EVERY provenance key to the envelope top level,
    # not just ``substrate_status`` — the failed-connector branch of
    # ``node_output_split._split_connector`` drops ``output``, so a failure that
    # carried only the one hand-duplicated key would reach failure inspection
    # with no witness provenance at all. Key set shared with the splitter, so
    # the two can never drift.
    for key in DISPATCH_PROVENANCE_FIELDS:
        if key in result and key not in envelope:
            envelope[key] = result[key]
    return envelope


async def _run_connector_dispatch(
    connector: Any,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
    dispatch_action: str,
) -> Any:
    """FAR-1141: route a ``dispatch`` operation to the named CI-runner method.

    ``pipeline_id`` resolves from the binding input (``data`` then ``filters``)
    and falls back to *resource*. An unknown ``dispatch_action`` raises a clear
    ``ValueError`` — a dispatch never silently falls through to ``query``.
    Results (``CIRun`` / ``CIRunLog`` / ``list[CIRun]``) are converted to plain
    dicts for state.
    """
    if dispatch_action == "trigger_run":
        result = await _dispatch_trigger_run(connector, resource, filters, data)
    elif dispatch_action == "get_run_status":
        result = await _dispatch_get_run_status(connector, filters, data)
    elif dispatch_action == "get_run_logs":
        result = await _dispatch_get_run_logs(connector, filters, data)
    elif dispatch_action == "list_runs":
        result = await _dispatch_list_runs(connector, filters, data)
    else:
        raise ValueError(
            f"Unknown dispatch_action {dispatch_action!r} — expected one of {sorted(_DISPATCH_ACTIONS)}",
        )
    return _dispatch_result_to_state(result)


async def _dispatch_trigger_run(connector: Any, resource: str, filters: dict[str, Any], data: dict[str, Any]) -> Any:
    """Dispatch ``trigger_run``; a malformed ``variables`` input fails loud."""
    pipeline_id = str(_dispatch_arg(filters, data, "pipeline_id", resource))
    branch = str(_dispatch_arg(filters, data, "branch", "") or "")
    raw_variables = _dispatch_arg(filters, data, "variables")
    variables: dict[str, Any] | None
    if raw_variables is None:
        variables = None
    elif isinstance(raw_variables, dict):
        variables = dict(raw_variables)
    else:
        # Fire-once doctrine: a malformed dispatch input must fail loud,
        # never fire the external job with silently dropped variables.
        raise ValueError("dispatch trigger_run 'variables' must be an object")
    return await connector.trigger_run(pipeline_id=pipeline_id, branch=branch, variables=variables)


async def _dispatch_get_run_status(connector: Any, filters: dict[str, Any], data: dict[str, Any]) -> Any:
    """Dispatch ``get_run_status``; a missing ``run_id`` fails loud."""
    run_id = _dispatch_arg(filters, data, "run_id")
    if not run_id:
        raise ValueError("dispatch get_run_status requires a 'run_id' input")
    return await connector.get_run_status(run_id=str(run_id))


async def _dispatch_get_run_logs(connector: Any, filters: dict[str, Any], data: dict[str, Any]) -> Any:
    """Dispatch ``get_run_logs``; a missing ``run_id`` fails loud."""
    run_id = _dispatch_arg(filters, data, "run_id")
    if not run_id:
        raise ValueError("dispatch get_run_logs requires a 'run_id' input")
    raw_cursor = _dispatch_arg(filters, data, "cursor")
    return await connector.get_run_logs(run_id=str(run_id), cursor=str(raw_cursor) if raw_cursor else None)


async def _dispatch_list_runs(connector: Any, filters: dict[str, Any], data: dict[str, Any]) -> Any:
    """Dispatch ``list_runs`` with an optional status filter and limit."""
    from farna.connectors.base import CIRunStatus

    raw_pipeline_id = _dispatch_arg(filters, data, "pipeline_id")
    raw_status = _dispatch_arg(filters, data, "status")
    status: CIRunStatus | None = None
    if raw_status is not None and raw_status != "":
        status = raw_status if isinstance(raw_status, CIRunStatus) else CIRunStatus(str(raw_status))
    limit = int(_dispatch_arg(filters, data, "limit", 20))
    return await connector.list_runs(
        pipeline_id=str(raw_pipeline_id) if raw_pipeline_id else None,
        status=status,
        limit=limit,
    )


async def _run_connector_action(
    connector: Any,
    op: str,
    resource: str,
    filters: dict[str, Any],
    data: dict[str, Any],
    *,
    dispatch_action: str = "trigger_run",
) -> Any:
    """Execute a connector ``write``/``query``/``dispatch`` action and return its result.

    FAR-1141: ``op == "dispatch"`` routes to the CI-runner method named by
    *dispatch_action* (guarded — an unknown selector raises ``ValueError``,
    never a silent fall-through to ``query``). Every action result is converted
    to plain JSON-serialisable state values, so a ``query`` node's
    ``ConnectorResult`` persists like any other node output.
    """
    from farna.connectors.base import ConnectorPayload, ConnectorQuery

    if op == "dispatch":
        return await _run_connector_dispatch(connector, resource, filters, data, dispatch_action)
    if op == "write":
        payload = ConnectorPayload(resource=resource, data=data)
        return _dispatch_result_to_state(await connector.write(payload))
    query = ConnectorQuery(resource=resource, filters=filters)
    return _dispatch_result_to_state(await connector.query(query))


def _guard_connector_secret_output(result: Any, node_id: str) -> dict[str, Any] | None:
    """FAR-418 secret hygiene: connector/secret OBJECTS are never valid port
    payload types — only opaque connector IDs may enter state.

    Guards the output before it is written into the run's state/ports. Returns
    a failed-artifact dict on violation, else ``None``.
    """
    from farna.core.capability_scope import (
        ScopeViolationError,
        assert_no_secret_objects,
        record_scope_violation,
    )

    try:
        assert_no_secret_objects(result, node_id=node_id)
    except ScopeViolationError as scope_err:
        record_scope_violation(node_id=node_id, target=scope_err.target, kind="secret")
        _log.exception("scope.violation node=%s secret=%s", node_id, scope_err.target)
        return {"artifacts": [{"node_id": node_id, "status": "failed", "error": str(scope_err)}]}
    return None


def _validate_connector_dispatch_config(
    node_def: dict[str, Any],
    *,
    node_id: str,
    op: str,
    node_type: str,
    dispatch_action: str,
    timeout: float | None,
) -> tuple[bool, float | None]:
    """Validate a connector node's dispatch/wait config at graph-build time.

    Returns ``(await_completion, dispatch_wait_seconds)``. Every malformed
    combination fails loud here so a hand-written graph never silently no-ops.
    """
    if op == "dispatch" and dispatch_action not in _DISPATCH_ACTIONS:
        # Fail loud at graph-build time — never a silent fall-through to query.
        raise ValueError(
            f"Unknown dispatch_action {dispatch_action!r} for node {node_id!r} — expected one of {sorted(_DISPATCH_ACTIONS)}",
        )
    # FAR-1141 slice 2: node-level wait config, read from node_def (the API /
    # CLI models persist these fields — they are NOT dropped at the boundary).
    raw_await_completion: Any = node_def.get("await_completion", False)
    if not isinstance(raw_await_completion, bool):
        raise ValueError(f"await_completion must be a bool for node {node_id!r}, got {raw_await_completion!r}")
    await_completion: bool = raw_await_completion
    raw_wait_timeout: Any = node_def.get("wait_timeout")
    dispatch_wait_seconds: float | None = None
    if op == "dispatch":
        dispatch_wait_seconds = _resolve_dispatch_wait_timeout(raw_wait_timeout, timeout, node_id)
    if op != "dispatch" and (await_completion or raw_wait_timeout is not None):
        # Mirror of the API's dispatch-only field rule: a declared-but-unread
        # wait config would be a silent no-op.
        raise ValueError(
            f"await_completion / wait_timeout are only read by a dispatch node's dispatch operation (node {node_id!r} uses op={op!r})",
        )
    if node_type == "dispatch" and op != "dispatch":
        # FAR-1141 (MAJOR 3): a dispatch node that does not route the dispatch
        # verb would silently run a QUERY — no job ever fired. The API model
        # rejects that at save time; a hand-written / legacy graph fails LOUD
        # here instead of silently doing nothing.
        raise ValueError(
            f"dispatch node {node_id!r} must route connector_binding.operation='dispatch' (got {op!r})",
        )
    if await_completion and dispatch_action != "trigger_run":
        # FAR-1141 (MAJOR 4): the wait loop only ever runs for trigger_run, so
        # await_completion on any other action is declared-but-unread.
        raise ValueError(
            f"await_completion=True requires dispatch_action='trigger_run' (node {node_id!r} uses {dispatch_action!r})",
        )
    if raw_wait_timeout is not None and not await_completion:
        # FAR-1141 (MAJOR 4): the wait window is only read when await_completion
        # is true — a wait_timeout with await_completion=false is never used.
        raise ValueError(
            f"wait_timeout requires await_completion=True for node {node_id!r}",
        )
    return await_completion, dispatch_wait_seconds


def _connector_resolve_or_error(
    binding: dict[str, Any],
    node_id: str,
    connector_type: str,
    allowed_connectors: list[str] | None,
) -> tuple[Any, dict[str, Any] | None]:
    """Enforce the connector scope, then resolve the binding connector.

    Returns ``(connector, None)`` on success, or ``(None, block)`` where
    *block* is the failure artifact to return from the node.
    """
    scope_block = _enforce_connector_scope(binding, node_id, connector_type, allowed_connectors)
    if scope_block is not None:
        return None, scope_block
    connector, error_artifact = _resolve_binding_connector(
        binding,
        node_id,
        allowed_connectors=allowed_connectors,
    )
    return connector, error_artifact
