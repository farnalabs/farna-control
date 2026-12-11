"""Node cost and token-usage helpers for the pipeline engine (FAR-3163).

Extracted verbatim from ``node_runner``: the self-reported cost extraction,
clamping and token-usage recovery helpers, plus the sandbox runtime cost
estimate. ``node_runner`` re-exports every name defined here so existing
importers and monkeypatch targets (e.g. ``node_runner._compute_sandbox_cost``)
keep resolving unchanged.
"""

import logging
import math
from typing import Any, TypeGuard

from farna.core.agent_event_evidence import parse_step_finish_evidence
from farna.core.cost_controller.breakdown.constants import (
    MAX_REPORTABLE_BAND_USD,
    MAX_REPORTABLE_USD_MIN,
)
from farna.core.cost_controller.breakdown.metrics import record_out_of_band
from farna.core.cost_controller.breakdown.params import (
    REPORTED_TOKEN_CHAIN,
    coerce_reported_token,
    is_proven_zero_token_usage,
)

_log = logging.getLogger(__name__)


# The raw returned value is a non-metric Python number (int/float, not bool).
def _is_real_number(value: Any) -> TypeGuard[int | float]:
    """True when *value* is a usable numeric metric (int/float, never bool).

    Guards the resource-cap killer against non-numeric / missing metric
    fields (an SDK or mock that reports None or an absent attribute must not
    be treated as an exceeded cap).
    """
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# The raw_reported display clamp for the node-output surface: the RAW value
# rides for audit, the SEPARATE clamped display field is what the UI/money
# formatter renders.
_NODE_OUTPUT_DISPLAY_CLAMP = 1e6


def _effective_self_reported_cap() -> float:
    """The per-node clamp ceiling (Settings knob, min-capped at the column cap).

    The sandbox-agent cost reader uses the CONSTANTS default via this name;
    the backend node_runner clamp is AUTHORITATIVE — the executor re-applies
    the Settings-knob clamp (effective value min-capped at the column cap) when
    it extracts ``model_cost_usd`` from the node output, so an upstream
    default drift can never bypass the knob.
    """
    try:
        from farna.settings import get_settings

        return float(get_settings().effective_max_self_reported_usd)
    except Exception:
        _log.debug("sandbox_cost.self_reported_cap_lookup_failed; using default", exc_info=True)
        from farna.core.cost_controller.breakdown.constants import MAX_SELF_REPORTED_USD

        return float(MAX_SELF_REPORTED_USD)


def _extract_reported_cost(
    output_json: Any,
    *,
    max_reportable_usd_min: float | None = None,
    max_reportable_band_usd: float | None = None,
    per_node_cap: float | None = None,
) -> tuple[float, float, bool, bool] | None:
    """Tri-state + BAND extraction — the SINGLE extraction authority.

    Returns ``(raw, clamped, was_clamped, out_of_band_high)`` for a POSITIVE
    finite numeric ``model_cost_usd`` (> 0), OR — FAR-653 — for an EXACT ZERO
    that the producer PROVES is a genuine zero. ``None`` for absent key,
    non-dict, non-numeric, NaN/Inf, negative, or bool (bool rejected
    explicitly). ``None`` => the key is NOT written.

    GENUINE-ZERO RULE (FAR-653): an explicit ``model_cost_usd: 0`` is a REAL
    report ONLY when the producer proves no token spend — the output's
    ``token_usage`` dict must carry every mandatory key (``input`` / ``output``
    / ``total``) present and zero, with every optional cache key, WHEN PRESENT,
    also zero (``is_proven_zero_token_usage``). An unproven zero (zero cost
    without the zero-token proof) is NOT a report — the keys stay absent and
    the ``missing_self_report`` warning applies. A sub-floor NON-ZERO value
    stays rejected.

    The raw input is read from ``model_cost_raw_usd`` WHEN PRESENT (the
    producer's pre-clamp value, written by the pipeline-side cost reader),
    falling back to
    ``model_cost_usd`` for legacy producers. The flags derive from the TRUE raw.

    CLAMP ORDER (pinned): the value is clamped at the per-node cap
    (``_effective_self_reported_cap()``, min-capped at the column cap) AND at
    the BAND CEILING (``MAX_REPORTABLE_BAND_USD`` = 50.0). Because band <
    per-node cap (50 < 10000), ``min(min(raw, cap), band) == min(min(raw,
    band), cap)`` — the final value is IDENTICAL regardless of clamp order.
    ``was_clamped = clamped != raw`` (ANY clamp — band OR per-node);
    ``out_of_band_high = raw > band``.

    SCHEMA-DRIFT FLAG READ AT THE TOP: the pipeline-emitted ``schema_drift``
    producer-wire key (the FATAL minimal dict ``{"schema_drift": true}``
    forwarded by write_output) returns ``None`` (no report) when truthy — a
    drifted-schema node reports NO cost. The COUNTER INCREMENT does NOT happen
    here (the provenance gate is evaluated in ``_enrich_union``, PR A2, where
    the frozen node-type map is in scope).
    """
    val_f = _read_reported_cost_raw(output_json)
    if val_f is None:
        return None
    if val_f == 0:
        # FAR-653 GENUINE-ZERO: an explicit 0 is a REAL report ONLY when the
        # producer proves no token spend (every mandatory ``token_usage`` key
        # present and zero; optional cache keys, when present, also zero). An
        # unproven zero is NOT a report — the keys stay absent and the
        # missing-self-report warning applies.
        if not is_proven_zero_token_usage(output_json.get("token_usage")):
            return None
        return 0.0, 0.0, False, False
    floor = float(max_reportable_usd_min) if max_reportable_usd_min is not None else float(MAX_REPORTABLE_USD_MIN)
    if val_f < floor:
        return None
    raw = val_f
    band = float(max_reportable_band_usd) if max_reportable_band_usd is not None else float(MAX_REPORTABLE_BAND_USD)
    clamped, out_of_band_high = _clamp_reported_cost(raw, per_node_cap, band)
    was_clamped = clamped != raw
    return raw, clamped, was_clamped, out_of_band_high


def _read_reported_cost_raw(output_json: Any) -> float | None:
    """Read the finite, non-negative numeric reported cost, or ``None``.

    The dict / schema-drift / bool / NaN-Inf / negative rejections shared by
    ``_extract_reported_cost``. The genuine-zero token proof stays in the
    caller (it needs the whole output dict, not only the numeric value).
    """
    if not isinstance(output_json, dict):
        return None
    if output_json.get("schema_drift"):
        return None
    val = output_json.get("model_cost_raw_usd")
    if val is None:
        val = output_json.get("model_cost_usd")
    if val is None or isinstance(val, bool):
        return None
    try:
        val_f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val_f) or val_f < 0:
        return None
    return val_f


def _clamp_reported_cost(raw: float, per_node_cap: float | None, band: float) -> tuple[float, bool]:
    """Clamp *raw* at the per-node cap and the band ceiling.

    Returns ``(clamped, out_of_band_high)``; a band-capped value records the
    out-of-band metric and logs the warning exactly as before.
    """
    cap = per_node_cap if per_node_cap is not None else _effective_self_reported_cap()
    clamped = min(raw, cap)
    out_of_band_high = False
    if clamped > band:
        clamped = band
        out_of_band_high = True
        record_out_of_band("cost_out_of_band_high")
        _log.warning(
            "cost_components_out_of_band_high",
            extra={"direction": "cost_out_of_band_high", "raw": raw, "clamped": clamped},
        )
    return clamped, out_of_band_high


#: Producer output.json ``token_usage`` key -> node-output field. The producer
#: contract (FAR-491) pins ``token_usage: {input, output, total, cache_read?,
#: cache_write?}`` — producer semantics are ``total = input + output`` and the
#: cache keys appear only when the sandbox's opencode.db exposes the columns.
#: DERIVED from the shared ``REPORTED_TOKEN_CHAIN`` (FAR-532 wave-2) so the
#: producer -> ``model_tokens_*`` -> ``reported_*`` -> counter chain cannot
#: drift between layers; reading order is (src, dst) — SOURCE first,
#: DESTINATION second — matching finalize's ``_REPORTED_TOKEN_FIELD_MAP``.
_TOKEN_USAGE_FIELD_MAP: tuple[tuple[str, str], ...] = tuple((binding.producer_key, binding.node_field) for binding in REPORTED_TOKEN_CHAIN)


def _build_token_usage_fields(output_json: Any) -> dict[str, Any]:
    """Build the node-output agent-reported token-usage fields (FAR-491).

    Reads ``token_usage`` from the sandbox agent's output.json (the same
    ``cost_source`` the self-reported cost extraction reads) and extracts
    ``model_tokens_input`` / ``model_tokens_output`` / ``model_tokens_total``
    / ``model_tokens_cache_read`` / ``model_tokens_cache_write``. A truthy
    producer ``schema_drift`` flag returns ``{}`` (no report) — a
    drifted-schema node reports NO tokens, mirroring
    ``_extract_reported_cost``. Tri-state per key via the SHARED
    ``coerce_reported_token`` predicate (FAR-532 wave-2 — the same rule
    finalize's fold and the telemetry accumulation apply): absent /
    non-numeric / bool / negative / above the plausibility ceiling → the key
    is OMITTED (never a ``0`` or ``null`` placeholder — mirrors
    ``_build_model_cost_fields``); an INTEGRAL float (``1234.0``) is
    tolerated and normalised to ``int`` (the cost extractor's finite-numeric
    tolerance pattern), a non-integral float stays invalid. A valid ``0``
    report is a real report and IS written. These fields are DISPLAY-ONLY:
    they feed ``node_telemetry_json`` and the union's ``reported_*``
    analytics fields, never an input to the system's built-in money math
    (operator-defined formulas may reference them).
    """
    if not isinstance(output_json, dict):
        return {}
    if output_json.get("schema_drift"):
        return {}
    usage = output_json.get("token_usage")
    if not isinstance(usage, dict):
        return {}
    fields: dict[str, Any] = {}
    for usage_key, field_name in _TOKEN_USAGE_FIELD_MAP:
        coerced = coerce_reported_token(usage.get(usage_key))
        if coerced is None:
            continue
        fields[field_name] = coerced
    return fields


#: FAR-1994: attribute under which a raised ``SandboxNodeFailedError`` carries
#: the recovered producer-shape ``token_usage``. ``sandbox_errors`` owns the
#: exception type, so the attribute is attached at the raise site with
#: ``setattr`` and read with ``getattr`` — the shared exception module is not
#: modified.
RECOVERED_TOKEN_USAGE_ATTR: str = "recovered_token_usage"


def _recover_token_usage_from_raw_output(raw_output: str | None) -> dict[str, int]:
    """Sum opencode ``step_finish`` token counters from a retained raw stream.

    FAR-1994: a ``sandbox_agent`` node that produces no parseable ``output.json``
    still burns tokens — the opencode CLI emits one JSONL ``step_finish`` event
    per model step, each carrying a ``tokens`` object — but the node output that
    normally carries ``token_usage`` never exists, so the run records zero.
    The retained raw output (up to the node's retention cap) holds those events;
    this recovers them.

    FAR-1914 M2: the parse itself lives in the langgraph-free leaf
    :func:`farna.core.agent_event_evidence.parse_step_finish_evidence` — ONE
    implementation shared with the cost finalizer (which is reachable from the
    API and must not import this module). The shipped CLI nests both ``tokens``
    and ``cost`` under ``part``; the leaf reads that shape only.

    Returns the PRODUCER ``token_usage`` shape
    ``{"input", "output", "total", "cache_read"?, "cache_write"?}`` — the same
    shape ``_build_token_usage_fields`` extracts — with every key SUMMED across
    every ``step_finish`` event present in the blob. ``cache_*`` keys appear
    only when the event stream carried a ``tokens.cache`` object.

    Agent-reported, not server-measured: callers route the result through the
    ``reported_*`` family (see :func:`recovered_reported_token_usage`).

    BOUNDED and fail-open: one linear pass, line by line; non-JSON lines, other
    event types, and invalid counters are skipped; ANY failure degrades to
    ``{}`` — this never raises and never changes the failure semantics of the
    run. An EMPTY dict means "no step_finish event found", which is distinct
    from a genuine zero report (a present event with zero counters).
    """
    tokens, _cost = parse_step_finish_evidence(raw_output)
    return tokens


def _attach_recovered_token_usage(exc: BaseException, raw_output: str | None) -> None:
    """Attach any recovered ``token_usage`` to *exc* for the executor to fold.

    Fail-open: no event (or a parse failure) attaches nothing, leaving the
    exception exactly as it was raised.
    """
    recovered = _recover_token_usage_from_raw_output(raw_output)
    if recovered:
        setattr(exc, RECOVERED_TOKEN_USAGE_ATTR, recovered)


def recovered_reported_token_usage(exc: BaseException) -> dict[str, int]:
    """The AGENT-REPORTED union token keys recovered for *exc*, or ``{}``.

    Maps the recovered producer shape onto the existing ``reported_*`` union
    family via the shared ``REPORTED_TOKEN_CHAIN`` — the SAME chain the
    producer -> ``model_tokens_*`` -> ``reported_*`` -> counter path uses — so
    the recovered figures are marked as agent-reported by construction and can
    never be mistaken for server-measured counters.

    Returns ``{}`` for any exception that carries no recovered usage (the
    common case) or an unusable one; never raises.
    """
    recovered = getattr(exc, RECOVERED_TOKEN_USAGE_ATTR, None)
    if not isinstance(recovered, dict) or not recovered:
        return {}
    fields = _build_token_usage_fields({"token_usage": recovered})
    return {binding.union_key: fields[binding.node_field] for binding in REPORTED_TOKEN_CHAIN if binding.node_field in fields}


def merge_recovered_token_usage(node_token_usage: dict[str, Any] | None, exc: BaseException) -> dict[str, Any] | None:
    """Fold *exc*'s recovered agent-reported tokens into a run accumulator.

    Returns ``node_token_usage`` unchanged when nothing was recovered (or the
    exception carries no node id), otherwise a NEW mapping whose entry for the
    failed node carries the recovered ``reported_*`` keys. The caller passes the
    result to ``finalize_cost``; the reported family is folded into the
    canonical counters ONLY for a node the server never measured (FAR-1033).

    Never raises.
    """
    reported = recovered_reported_token_usage(exc)
    node_id = getattr(exc, "node_id", None)
    if not reported or not isinstance(node_id, str) or not node_id:
        return node_token_usage
    merged = dict(node_token_usage or {})
    entry = dict(merged.get(node_id) or {})
    entry.update(reported)
    merged[node_id] = entry
    return merged


def _build_model_cost_fields(output_json: Any) -> dict[str, Any]:
    """Build the node-output model-cost fields (audit + display + flags).

    Returns an EMPTY dict when the node carries no report (the keys are ABSENT
    — an UNPROVEN ``0.0`` is never written as a report). When a report exists
    the fields are: ``model_cost_usd`` (clamped), ``model_cost_raw_usd``
    (pre-clamp, for audit), ``model_cost_display_usd`` (clamped-at-1e6 — the
    UI/money formatter renders THIS field, so the raw value never reaches the
    money path), ``model_cost_clamped`` and ``model_cost_out_of_band_high``
    (BOTH written UNCONDITIONALLY — true/false explicitly, derived from the
    TRUE raw so a legacy or hostile marker already on the node output can
    never survive). FAR-653: a PROVEN genuine zero IS a report — the fields
    are written with ``0.0`` / ``False`` values.
    """
    extracted = _extract_reported_cost(output_json)
    if extracted is None:
        return {}
    raw, clamped, was_clamped, out_of_band_high = extracted
    display = min(clamped, _NODE_OUTPUT_DISPLAY_CLAMP)
    return {
        "model_cost_usd": clamped,
        "model_cost_raw_usd": raw,
        "model_cost_display_usd": display,
        "model_cost_clamped": was_clamped,
        "model_cost_out_of_band_high": out_of_band_high,
    }


# Per-run agent runtime cost: E2B sandbox hourly rate (USD) used to estimate
# sandbox_agent node cost from wall-clock time. E2B bills per-second sandbox
# uptime, so (elapsed_seconds / 3600) x rate is a faithful cost estimate.
# Default reflects the dashboard-confirmed opencode template = 2 vCPU / 2 GiB
# at E2B per-second rates (~$0.133/hr). Operators can override via
# E2B_SANDBOX_USD_PER_HOUR. This fallback only applies when settings
# cannot be imported; keep it in sync with settings.py's
# `e2b_sandbox_usd_per_hour` default.
_E2B_SANDBOX_USD_PER_HOUR = 0.13
try:
    from farna.settings import get_settings

    _E2B_SANDBOX_USD_PER_HOUR = float(get_settings().e2b_sandbox_usd_per_hour)
except Exception:
    _log.debug("sandbox_cost.e2b_rate_lookup_failed; using default", exc_info=True)


def _e2b_rate_runtime() -> float:
    """The E2B hourly rate read at RUNTIME via ``get_settings()`` (§3.3).

    Routing the rate through ``get_settings()`` at RUNTIME (instead of the
    import-time read) is a REAL code change: an env override of
    ``E2B_SANDBOX_USD_PER_HOUR`` must move the boundary everywhere — including
    this legacy fallback path — without a process restart. Falls back to the
    module default when Settings is unavailable (never raises).
    """
    try:
        from farna.settings import get_settings

        return float(get_settings().e2b_sandbox_usd_per_hour)
    except Exception:
        _log.debug("sandbox_cost.e2b_rate_runtime_lookup_failed; using default", exc_info=True)
        return _E2B_SANDBOX_USD_PER_HOUR


def _compute_sandbox_cost(elapsed_seconds: float, output_json: Any) -> float:
    """Estimate the USD cost of a sandbox_agent dispatch.

    Combines Farna Control's own sandbox uptime estimate (wall-clock seconds at the
    RUNTIME Settings E2B hourly rate) with the agent's self-reported cost
    estimate (``cost_estimate_usd`` in its structured output contract, written
    by the agent to /home/user/output.json). Non-finite estimates (NaN/inf) are
    discarded. Returns a plain JSON-serialisable float.
    """
    rate = _e2b_rate_runtime()
    sandbox_cost = round((elapsed_seconds / 3600.0) * rate, 6)
    agent_reported_cost = 0.0
    if isinstance(output_json, dict):
        try:
            agent_reported_cost = float(output_json.get("cost_estimate_usd") or 0)
        except (TypeError, ValueError):
            agent_reported_cost = 0.0
        if not math.isfinite(agent_reported_cost):
            agent_reported_cost = 0.0
    total = sandbox_cost + agent_reported_cost
    if not math.isfinite(total):
        return 0.0
    return round(total, 6)
