"""Sandbox command-construction and return-contract seam moved from :mod:`node_runner`.

Holds the sandbox_agent command/return-contract wrappers carved out of
:mod:`node_runner` with no behaviour change: the command-builder helpers
(env-var secret resolution, the sandbox envs dict, the git-content
command/prompt resolution, prompt/command template rendering, the log-redirect
wrapper), the dispatch context adapters (``_SandboxExecContext`` and its
``_exec_*`` wrappers over the in-flight seam), the sandbox stdout capture and
``output.json`` parse wrappers, and the Agent Return Contract builder (the
``_SandboxNodeOutput`` envelope, per-datum provenance, the synthetic-failure
marker dual-write and the provider-error formatter).

This is a pure move: the command quoting/escaping, the output parse and the
return-contract/sentinel semantics are byte-for-byte the code that lived in
:mod:`node_runner` and must stay that way. In particular:

* the ``_build_sandbox_envs`` precedence (system profile < runner bindings <
  node envs) and the script-mode credential opt-out are unchanged;
* an unresolved ``{{ secrets.KEY }}`` reference is still OMITTED, never
  emptied, so it cannot clobber a system-injected default;
* the rendered agent command still fails closed on an empty result, and
  git-content refs still fail closed on an unpinned or embedded token;
* the envelope key set/order, the synthetic-failure marker dual-write and the
  reported-datum provenance map are unchanged.

Dependency direction: this module imports only ``farna.core`` boundaries and
sibling pipeline-engine modules and never from :mod:`node_runner` - that would
recreate the cycle this extraction removes. ``node_runner`` re-imports and
re-exports every name here, so its intra-module references and every
monkeypatch string target that targets ``...node_runner.<name>`` keep
resolving for call sites that stay in ``node_runner``.
"""

import asyncio
import json
import os
import re as _re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from dataclasses import replace as _dc_replace
from typing import Any, NamedTuple, cast

import jinja2

from farna.core.capability_scope import filter_run_context_scope
from farna.core.credential_issuer import IssuedRunCredential, default_credential_issuer
from farna.core.guardrails.loop_intercept import LoopInterceptConfig
from farna.core.model_class_registry import effective_model_template_value
from farna.core.parameter_validation import guard_resolved_parameters
from farna.core.pipeline_engine import node_provider_seams as _provider_seams
from farna.core.pipeline_engine.node_cost import (
    _TOKEN_USAGE_FIELD_MAP,
    _build_model_cost_fields,
    _build_token_usage_fields,
)
from farna.core.pipeline_engine.node_inflight import (
    _sandbox_acquire_dispatch_marker,
    _sandbox_clear_dispatch_marker,
    _sandbox_store_dispatch_marker_sandbox,
    _sandbox_store_script_lease,
)
from farna.core.pipeline_engine.node_runner_common import (
    _log,
    _parse_uuid_opt,
    _redact_raw_output,
)
from farna.core.pipeline_engine.sandbox_mode import sandbox_jinja_environment
from farna.core.provenance import PROVENANCE_KEY, PROVENANCE_REPORTED
from farna.util.sandbox_render import TemplateRenderError, render_template

_MAX_OTEL_LOG_ATTR = 32768
_MAX_ERROR_MSG = 500


_OUTPUT_READ_TIMEOUT = 30.0  # max seconds to wait for sandbox output after command times out


# FAR-510: machine marker stamped on a sandbox_agent synthetic failure envelope
# (the generic-exception path). The executor's finalize-time downgrade predicate
# requires ``status == "failed"`` AND this field True. Single source of truth so
# runner and executor cannot drift.
# Persisted value: NAMESPACED on purpose. The finalize scan also inspects the
# pure agent return (``outputs_json``) for the envelope fields, so the marker
# key must be collision-resistant: a bare ``synthetic_failure`` would let an
# agent-authored ``{"status": "failed", "synthetic_failure": true}`` masquerade
# as the runner's marker and downgrade a run that should finalize complete.
# The product namespace keeps it out of the agent's business JSON. Rename the
# CONSTANT, never the string.
SYNTHETIC_FAILURE_MARKER = "farna_control_synthetic_failure"
#: Legacy key written by releases before the rebrand. Persisted node telemetry
#: (and older ``outputs_json`` rows) can still carry it, and a run can outlive a
#: rolling deploy, so the writer stamps BOTH keys (dual-write) and the finalize
#: predicate reads BOTH (dual-read) until the drop release. Do not write only
#: this key.
LEGACY_SYNTHETIC_FAILURE_MARKERS: tuple[str, ...] = ("modulo_synthetic_failure",)


def _wrap_sandbox_command_with_log_redirect(wrapped_cmd: str, log_path: str) -> str:
    """Group the sandbox command in a subshell and redirect all output to log_path.

    Newline-safe FAR-651: the opening paren and closing paren each sit on
    their OWN line. An inline wrap (`( {cmd} ) > log`) appends ` ) > log` to
    the command's final line — which breaks any command whose final line must
    stand alone, notably a heredoc terminator without a trailing newline
    (`PYFAR647 ) > log` never matches the bare delimiter → unterminated
    heredoc → bash exit 2 → the agent never runs). A command that already
    ends with a newline just gains a harmless blank line before the paren.
    """
    return f"(\n{wrapped_cmd}\n) > {log_path} 2>&1"


_secret_ref_re = _re.compile(r"^\{\{\s*secrets\.(\w+)\s*\}\}$")


async def resolve_env_var_refs(
    env_vars: dict[str, Any],
    resolver: Callable[[str], Awaitable[str | None]],
) -> dict[str, str]:
    """Resolve ``{{ secrets.KEY }}`` references in env var values.

    Non-reference values pass through unchanged. ``{{ secrets.KEY }}`` values
    are resolved via *resolver*; an UNRESOLVED reference (resolver returns
    None) is OMITTED from the returned dict with a warning naming the key
    FAR-480. It is never resolved to an empty string: an empty value would
    still reach the sandbox envs dict and CLOBBER the system-injected default
    (e.g. the host GITHUB_TOKEN), silently breaking the sandbox credential.
    Never raises.
    """
    resolved: dict[str, str] = {}
    for key, value in env_vars.items():
        m = _secret_ref_re.fullmatch(str(value))
        if m:
            secret_key = m.group(1)
            resolved_value = await resolver(secret_key)
            if resolved_value is None:
                _log.warning(
                    "env_var.secret_ref_not_found: env var %s references secret %r which could not be resolved — key omitted from sandbox envs",
                    key,
                    secret_key,
                )
                continue
            resolved[key] = resolved_value
        else:
            resolved[key] = value
    return resolved


_SANDBOX_SESSION_LOST_SUMMARY = "No output from agent - session interrupted"


def _is_sandbox_session_lost_echo(output_json: Any) -> bool:
    """True when output.json is the E2B wrapper's fallback echo for a dead session.

    Matched on the wrapper's exact placeholder summary (and the ``error`` field
    as a secondary surface), AND on ``status == "failed"`` — the wrapper always
    writes ``"status":"failed"`` on the echo. Requiring the failed status is the
    anti-false-positive guard: a genuine agent verdict that merely MENTIONS
    session interruption (e.g. "the session was interrupted, here is what I
    completed") carries a ``summary`` without the dead-session signature, and a
    non-failed status can never be the wrapper's dead-session echo. Non-dict /
    non-matching output is never misread.
    """
    if not isinstance(output_json, dict):
        return False
    if output_json.get("status") != "failed":
        return False
    summary = output_json.get("summary")
    error = output_json.get("error")
    haystack = [s for s in (summary, error) if isinstance(s, str)]
    return any(_SANDBOX_SESSION_LOST_SUMMARY in s for s in haystack)


async def _read_org_vault_secret(
    session_factory: Callable[..., Any],
    org_uuid: uuid.UUID,
    secret_key: str,
) -> str | None:
    """Read one secret from the org vault under the org's RLS context.

    Returns ``None`` when the key is not in the vault or the read fails (the
    failure is logged, never raised) — the ref is then omitted from the
    sandbox env rather than failing the node.
    """
    from farna.core.secrets_backend import create_secrets_backend
    from farna.db.rls import set_rls_execution_context, set_rls_org
    from farna.settings import get_settings

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            backend = create_secrets_backend(fernet_key=get_settings().fernet_key, session=session)
            return await backend.get_secret(secret_key)
    except KeyError:
        return None  # not in vault -> return None
    except Exception:
        _log.exception("env_var.secret_resolve_error", extra={"secret_key": secret_key})
        return None


async def _sandbox_resolve_secret_ref(
    secret_key: str,
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
) -> str | None:
    """Resolve a ``{{ secrets.KEY }}`` reference to a string value.

    The org vault (per-org encrypted secrets table) is consulted first
    so pipelines resolve against the tenant's stored secrets and honour
    rotation on every run. Returns None if the key is not in the vault
    (does NOT fall back to the process environment to prevent secret
    exfiltration via pipeline references).

    FAR-480: the unresolvable-context paths (no session_factory, missing or
    invalid org_id) log a warning naming the secret key — they used to be
    silent, which made an unresolved ``{{ secrets.X }}`` env ref invisible in
    production until the sandbox failed on the missing credential.
    """
    if session_factory is None:
        _log.warning(
            "env_var.secret_ref_no_db_context: secret %r cannot be resolved from the org vault (no DB session factory on this execution path) — ref will be omitted from sandbox envs",
            secret_key,
        )
        return None
    org_uuid = _parse_uuid_opt(org_id)
    if org_uuid is None:
        _log.warning(
            "env_var.secret_ref_no_org_context: secret %r cannot be resolved from the org vault (run org_id is missing or invalid) — ref will be omitted from sandbox envs",
            secret_key,
        )
        return None
    return await _read_org_vault_secret(session_factory, org_uuid, secret_key)


async def _sandbox_issue_run_credential_for_sandbox(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str,
    node_id: str,
    sandbox_timeout: int,
) -> IssuedRunCredential | None:
    """Issue a run-scoped Farna Control credential for this sandbox FAR-1690 slice A1.

    EVERY sandbox dispatch — script AND llm mode — issues a short-TTL,
    run-scoped runner-role API key through the :class:`CredentialIssuer` seam
    (``core.credential_issuer``). The default Farna Control-minted provider computes
    the TTL as ``max(15 min, node_timeout + 5 min)`` capped by the org max
    (default 1 hour), links the key to the run (``OrgApiKey.run_id``), and
    stamps the issuance provenance ``self_minted`` (attested — NEVER
    ``observed``).

    Fail-open: a mint failure returns ``None`` — the sandbox runs without the
    key rather than failing the dispatch. The raw secret rides on the returned
    handle only; it is NEVER logged, checkpointed, or placed in LangGraph state.
    """
    issuer = default_credential_issuer()
    issued = await issuer.issue_for_run(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        sandbox_timeout=sandbox_timeout,
    )
    if issued is not None:
        # Provenance is stamped on the run's telemetry (attested evidence), in
        # addition to the ``FARNA_CONTROL_CREDENTIAL_PROVENANCE`` env stamp applied by
        # the dispatch site.
        _emit_script_span_event(
            "credential.issued",
            {"run_id": run_id, "node_id": node_id, **issuer.describe()},
        )
    return issued


def _emit_script_span_event(name: str, attrs: dict[str, Any]) -> None:
    """Emit an OTel span event for script-mode milestones FAR-296 Phase 5a."""
    try:
        from opentelemetry import trace as _otel_trace

        _span = _otel_trace.get_current_span()
        if _span.is_recording():
            _span.add_event(name, {k: str(v)[:_MAX_OTEL_LOG_ATTR] for k, v in attrs.items()})
    except Exception:  # noqa: S110  # nosec B110 -- never fail on observability
        pass


@dataclass(frozen=True)
class _SandboxNodeConfig:
    """Immutable per-node configuration for a sandbox-agent dispatch.

    Groups the node_def-derived parameters that previously flowed into
    ``_sandbox_agent_impl`` as ~20 separate keyword arguments. Building this
    once at node-construction time (``make_sandbox_agent_fn``) gives the
    dispatch path a single cohesive config object and removes the excess
    argument surface. ``frozen=True`` keeps the config read-only for the
    duration of a dispatch — a node must never mutate its own configuration.
    """

    node_id: str
    node_def: dict[str, Any]
    sandbox_mode: str
    agent_command: str
    agent_prompt_template: str
    template_id: str
    egress_policy: str | None
    egress_allowlist: list[dict[str, Any]] | None
    resource_limits: dict[str, Any] | None
    read_only: bool
    git_credentials: str | None
    wallclock_budget_seconds: int | None
    output_schema_json: dict[str, Any] | None
    input_schema_json: dict[str, Any] | None
    sandbox_timeout: int
    stall_timeout_override: Any
    context_files: dict[str, str]
    enable_heartbeat: bool
    watch_log_path: str | None
    stdout_percentage_delta: float | None
    watch_globs: list[str]
    stdout_retention_mode: str
    stdout_max_bytes: int | None
    # FAR-811: pipeline-level default for sandbox stdout retention, threaded
    # from the pipeline model through graph compilation.  When the node did not
    # explicitly set stdout_retention_mode (raw key absent from node_def), the
    # pipeline default's mode/max_bytes are inherited before the org ceiling
    # clamp.  Node-explicit settings always win.
    pipeline_stdout_retention_config: dict[str, Any] | None
    delivery_sentinel: str | None
    # FAR-1273: explicit trigger for the FAR-1264 one-PR-per-run gh guard.
    # Distinct from delivery_sentinel FAR-228 idempotency only — the guard
    # arms on THIS flag and nothing else.
    single_pr_per_run: bool
    loop_intercept_config: LoopInterceptConfig | None
    session_factory: Callable[..., Any] | None
    single_sandbox_node: bool
    # FAR-800: managed workspace inputs.  List of input dicts from the node
    # definition (url, dest, ref, connector_instance_id).  Resolved host-side
    # before sandbox creation, provisioned inside the sandbox.
    workspace_inputs: list[dict[str, Any]]
    # FAR-899: schema validator mode for output validation.
    # Resolved at runtime from the effective-setting store via
    # resolve_schema_validator_mode(); the env var FARNA_CONTROL_SCHEMA_VALIDATOR_MODE
    # is a first-boot seed only.  Default: "lenient".
    schema_validator_mode: str = "lenient"
    # FAR-899: schema identifier and version for logging/repair.
    schema_id: str = "unknown"
    schema_version: int = 0


_UNSET = object()


class _SandboxNodeOutput(NamedTuple):
    """Grouped output fields for a sandbox_agent node envelope.

    The sandbox_agent dispatch builds its ``{artifacts, output}`` envelope in
    three places (success, schema-failed, generic-exception) with subtly
    different key sets. Grouping the fields into this NamedTuple and routing
    them through ``_build_sandbox_node_envelope`` removes the triplicated dict
    construction while keeping each path's exact key presence (sentinel
    ``_UNSET`` = key omitted).
    """

    status: str
    summary: str
    exit_code: int
    wall_clock_time_ms: int
    cost_estimate_usd: float
    cost_source: Any = None
    output_json: Any = _UNSET
    agent_stdout: str = ""
    agent_stderr: str = ""
    stdout_length: int = 0
    stderr_length: int = 0
    # FAR-792: True when the captured stdout exceeded the node's effective
    # retention cap (512KB "tail" default, or stdout_max_bytes in "full"
    # mode) and the stored agent_stdout/agent_stderr were truncated. Default
    # False so honest envelopes carry no key at all (backwards-compatible).
    stdout_truncated: bool = False
    # FAR-811: when the redacted stdout exceeds the retention cap, a pointer to
    # the FULL redacted transcript in the artifact store is surfaced here
    # ({rel_path, size_bytes, sha256, stream, compression, truncated: False,
    # redacted: True}). Absent (default) = today's inline-only behaviour.
    stdout_artifact: Any = _UNSET
    # FAR-879: stdout parity — when the redacted stderr exceeds the retention
    # cap, a pointer to the FULL redacted stderr transcript in the artifact
    # store is surfaced here. Absent (default) = no stderr artifact.
    stderr_artifact: Any = _UNSET
    attempt_key: str | None = None
    changed_files: Any = _UNSET
    pr_url: Any = _UNSET
    agent_status: Any = _UNSET
    agent_outcome: Any = _UNSET
    stall_reason: Any = _UNSET
    sandbox_session_lost: Any = _UNSET
    error_type: Any = _UNSET
    error_message: Any = _UNSET
    sandbox_id: Any = _UNSET
    sandbox_log_tail: Any = _UNSET
    # FAR-800: workspace input drift detection results.  List of per-input
    # drift dicts (dest, expected_sha, final_sha, drift_detected).  Default
    # empty list; populated only when workspace inputs are configured.
    workspace_drift: Any = _UNSET
    # FAR-800: first-class run flag — True when ANY workspace input drifted.
    workspace_drift_detected: Any = _UNSET
    # FAR-510: True ONLY on the runner's synthetic failure envelopes (the
    # executor's downgrade predicate keys on this marker, never on summary
    # text). Default False so honest envelopes carry no marker key at all.
    modulo_synthetic_failure: bool = False


def _format_sandbox_provider_error(exc: Exception, provider_exc_type: type | None = None) -> str:
    """Compose a run-output-safe error message, optionally enriching a typed error.

    FAR-511: a bare ``str(exc)`` may carry the HTTP status (e.g. ``400: Timeout
    cannot be greater than 1 hours``) while the provider's response body carries
    extra detail. When ``provider_exc_type`` is supplied and matches the
    exception, append the response body so ``get_run_output`` reveals the full
    provisioning failure rather than a masked "Sandbox agent execution failed".

    FAR-1050 R6: the sandbox dispatch no longer holds an e2b SDK exception —
    node_runner's direct path, and its ``SandboxException`` import, were deleted
    — so the dispatch call site passes no ``provider_exc_type``. The enrichment
    hook remains as the generic typed-provider seam (exercised by unit tests)
    rather than being removed.
    """
    msg = str(exc)[:_MAX_ERROR_MSG]
    if provider_exc_type is not None and isinstance(exc, provider_exc_type):
        response = getattr(exc, "response", None)
        if response is not None:
            body = getattr(response, "text", None)
            if not body and isinstance(response, (dict, list)):
                try:
                    body = json.dumps(response)
                except (TypeError, ValueError):
                    body = None
            if body:
                msg = f"{msg} — {body}"[:_MAX_ERROR_MSG]
    return msg


def _set_envelope_sentinels(inner: dict[str, Any], output: _SandboxNodeOutput, attrs: tuple[str, ...]) -> None:
    """Copy sentinel-gated optional fields onto the envelope inner dict.

    Each named ``output`` attribute is set under its own name ONLY when it was
    left at the ``_UNSET`` sentinel; the insertion order follows *attrs* so the
    emitted key set — and its order — is identical to the per-field ``if``
    form it replaces.
    """
    for attr in attrs:
        value = getattr(output, attr)
        if value is not _UNSET:
            inner[attr] = value


#: FAR-1780: the sandbox envelope cost/token datum fields whose values are
#: extracted from the producer's ``output.json``. DERIVED from the extraction
#: vocabularies above (the token destinations + the agent's declared cost
#: fields ``model_cost_usd`` / ``model_cost_raw_usd``) so the reported-datum
#: stamp list cannot drift from what those helpers actually emit — a key
#: lands here only if an extraction helper can emit it FROM THE REPORT.
#:
#: ``model_cost_display_usd`` / ``model_cost_clamped`` /
#: ``model_cost_out_of_band_high`` are deliberately EXCLUDED: they are
#: ENGINE-COMPUTED, never agent claims. ``_build_model_cost_fields`` writes
#: them UNCONDITIONALLY per report (the display clamp value and the explicit
#: clamp / out-of-band flags derived from the TRUE raw), so per-key presence
#: identifies nothing about the producer — stamping them would over-attest
#: engine derivations as producer claims (matching finalize.py's
#: ``_UNION_PROVENANCE_DATUM_KEYS``, which excludes exactly those three).
_SANDBOX_AGENT_COST_DATUM_FIELDS: frozenset[str] = frozenset(dst for _, dst in _TOKEN_USAGE_FIELD_MAP) | frozenset(
    {
        "model_cost_usd",
        "model_cost_raw_usd",
    }
)


#: FAR-1780: the extraction datums lifted verbatim from a parsed producer
#: ``output.json`` (the main extraction branch). For EACH datum the map
#: ``_EXTRACTED_DATUM_SOURCE_KEYS`` below names the report key it is lifted
#: from — these carry the agent's OWN report ONLY when that branch ran (llm
#: mode): script mode never extracts (its summary is engine-generated), and
#: when output.json fails to parse the builder's ``changed_files``/``pr_url``
#: are empty placeholders, not an agent report. The datum tuple is kept as
#: the declarative vocabulary (test suites and future union propagation read
#: it); the stamp loop walks the key map, which cannot name a key outside it.
_EXTRACTED_DATUM_SOURCE_KEYS: dict[str, str] = {
    "summary": "summary",
    "changed_files": "changed_files",
    "pr_url": "pr_url",
    "agent_status": "status",
    "agent_outcome": "outcome",
}
_SANDBOX_AGENT_EXTRACTION_DATUM_FIELDS: tuple[str, ...] = tuple(
    _EXTRACTED_DATUM_SOURCE_KEYS,
)


def _sandbox_summary_is_reported(output: _SandboxNodeOutput, report: dict[str, Any]) -> bool:
    """True when the envelope summary IS the producer's reported summary.

    The engine rewrites ``summary`` for a failed command or a generic
    exception, and an extraction over an empty / missing report summary is
    engine-authored — neither is an agent claim.
    """
    producer_summary = report.get("summary", "")
    return bool(producer_summary) and output.summary == producer_summary


def _sandbox_extracted_datum_is_reported(output: _SandboxNodeOutput, key: str) -> bool:
    """True when an extracted datum reflects the producer's absorbed report.

    ``agent_status`` / ``agent_outcome`` are stamped only when the extraction
    actually absorbed a string (a non-string report value, or a session-lost
    echo, leaves the engine-authored ``None``). The other extraction datums
    have no engine placeholder that can masquerade as a claim once their
    source key is present.
    """
    if key not in {"agent_status", "agent_outcome"}:
        return True
    return isinstance(getattr(output, key), str)


def _sandbox_reported_extraction_datums(output: _SandboxNodeOutput, report: dict[str, Any]) -> dict[str, Any]:
    """The extraction datums the producer's ``output.json`` actually supplied."""
    reported: dict[str, Any] = {}
    for key, source_key in _EXTRACTED_DATUM_SOURCE_KEYS.items():
        if key == "summary":
            if _sandbox_summary_is_reported(output, report):
                reported[key] = PROVENANCE_REPORTED
        elif source_key in report and _sandbox_extracted_datum_is_reported(output, key):
            reported[key] = PROVENANCE_REPORTED
    return reported


def _sandbox_reported_datum_provenance(inner: dict[str, Any], output: _SandboxNodeOutput, *, sandbox_mode: str) -> dict[str, Any]:
    """The per-datum ``provenance`` map for a sandbox_agent envelope FAR-1780.

    A sandbox envelope MIXES agent-claimed and engine-observed facts, so the
    whole-dict stamp the dispatch arm applies would over-claim
    ``exit_code`` / ``wall_clock_time_ms``. Instead the envelope types its
    agent-claimed datums ``reported`` under the ONE envelope ``provenance``
    key as a per-datum map — ``{datum_name: PROVENANCE_REPORTED}`` — leaving
    every engine-observed datum unstamped.

    Classifying *which* keys are agent-reported:

    - ``output_json`` IS the verbatim producer surface — always reported when
      present, in every sandbox mode (script mode's parsed output included:
      it is still the substrate's own report).
    - the extraction keys are reported ONLY in llm mode (``sandbox_mode ==
      "llm"`` — the validated LLM-mode value; legacy builders passing no mode
      keep their unstamped key set) AND the producer's report actually wrote
      each datum's SOURCE key (the ``_EXTRACTED_DATUM_SOURCE_KEYS`` map —
      e.g. ``agent_status`` is lifted from the report's ``status`` key, so a
      literal ``"agent_status"`` report key stamps nothing under it) —
      ``changed_files``/``pr_url`` defaults for an omitted key (``[]`` /
      ``""``) and the absorbed status keys' engine-None (a non-string report
      value, or a session-lost echo the extraction refuses to absorb) are
      engine placeholders, not agent claims. ``summary`` additionally ONLY
      when the envelope's summary value IS the one extracted from the
      producer's ``output.json``. Two substitutions produce an engine value:
      the failed-node substitution replaces an empty extracted summary with
      ``command_error`` / "Sandbox agent command failed", and the generic
      exception envelope stamps the ``SANDBOX_AGENT_FAILED_SUMMARY``
      constant — in both the envelope value differs from (or the extraction
      found nothing in) ``output.json``, so neither is agent-reported.
    - the cost/token fields are reported per-key presence: those extraction
      helpers emit a key only for a real producer report (an unproven zero is
      never written), so presence alone identifies an agent claim. The three
      ENGINE-COMPUTED cost annotations (``model_cost_display_usd``,
      ``model_cost_clamped``, ``model_cost_out_of_band_high``) are explicitly
      NOT in this set — they are written UNCONDITIONALLY per report
      (display clamp + flags derived from the TRUE raw), so presence never
      identifies an agent claim for them.

    Engine-observed or engine-derived keys (``status``, ``exit_code``,
    ``wall_clock_time_ms``, ``cost_estimate_usd``, ``agent_stdout``/stderr and
    their lengths/artifacts, ``error_*``, ``sandbox_*``, ``stall_reason``,
    ``workspace_drift*``, ``provider``/``via_provider``) are deliberately NOT
    stamped — stamping them would attest Farna Control's own measurements as producer
    claims (the taxonomy's over-claim failure mode).
    """
    reported: dict[str, Any] = {}
    if output.output_json is not _UNSET:
        reported["output_json"] = PROVENANCE_REPORTED
    if sandbox_mode == "llm" and isinstance(output.output_json, dict):
        reported.update(_sandbox_reported_extraction_datums(output, output.output_json))
    reported.update(dict.fromkeys(_SANDBOX_AGENT_COST_DATUM_FIELDS & set(inner), PROVENANCE_REPORTED))
    return reported


def _build_sandbox_node_envelope(
    *,
    node_id: str,
    output: _SandboxNodeOutput,
    exclude_from_output: frozenset[str] = frozenset(),
    provider: str = "",
    via_provider: bool = False,
    sandbox_mode: str = "",
    legacy_format: bool = False,
) -> dict[str, Any]:
    """Assemble a sandbox_agent node envelope from grouped output fields.

    NEW FORMAT (default, legacy_format=False): Returns a split envelope with
    three top-level keys:
      - ``output``: the PURE agent return (``output_json`` for sandbox_agent)
      - ``telemetry``: exhaustive telemetry (what ``split_node_output`` extracts
        as telemetry for sandbox_agent)
      - ``artifacts``: the ``[{node_id, status, output}]`` accumulator entry.
        This is NOT the split channel — it is the LangGraph state channel the
        ``_pipeline_state_reducer`` CONCATENATES into ``state["artifacts"]`` so
        the state readers that resolve a node by id keep working: HITL
        gate-eval resolution (``_resolve_gate_eval_target`` / FAR-311),
        DAG-ancestor work-item-ref folding (``_fold_ancestor_emission_refs`` /
        FAR-795) and the evidence probes. Dropping it from the return silently
        emptied those for every graph downstream of a sandbox node FAR-130.
        Its ``output`` carries the FULL inner field set; ``split_node_output``
        keys on the ``output``+``telemetry`` channels, never on the artifact,
        so the accumulator is never re-split or double-counted.

    LEGACY FORMAT (``legacy_format=True``): Returns the legacy envelope shape
    ``{artifacts: [{node_id, status, output}], output}``. TEST-SUPPORT ONLY —
    production callers never pass ``legacy_format=True``; it exists so the
    executor/finalize tests can build pre-split legacy envelopes to exercise
    the read-side fallbacks. The artifact's inner ``output`` carries the FULL
    field set; the top-level ``output`` is the reduced telemetry view that
    omits ``output_json`` and ``exit_code`` plus any caller-supplied
    artifact-only keys.

    FAR-1050 (ADR 040 "Flag and revert observability"): passing a non-empty
    ``provider`` stamps BOTH the resolved tier and the provider-routing
    state (``via_provider``) onto the envelope, which the P1b splitter folds
    into ``node_telemetry_json`` verbatim — every run is then attributable
    to provider-mediated execution. Both keys are emitted together. The
    ``FARNA_CONTROL_E2B_VIA_PROVIDER`` flag ``via_provider`` once reported was
    RETIRED by FAR-1050 R6 (PR #1033) — the provider path is unconditional —
    so the key is a historical attribution field; callers that pass no tier
    (the Bundled Runner route) get neither, so their envelope key set is
    unchanged.

    FAR-1780: passing ``sandbox_mode`` (the node's validated sandbox mode)
    lets the builder type the envelope's agent-claimed datums. When the
    reported-datum map is non-empty it is stamped under the ONE envelope
    ``provenance`` key into BOTH views (see
    :func:`_sandbox_reported_datum_provenance` for the per-datum rules).
    Callers that pass no mode get no stamp (builder-level tests construct
    partial envelopes that way); the production paths always pass it.
    """
    # Build the full inner dict (same as before)
    inner: dict[str, Any] = {
        "status": output.status,
        "summary": output.summary,
        "exit_code": output.exit_code,
        "wall_clock_time_ms": output.wall_clock_time_ms,
        "cost_estimate_usd": output.cost_estimate_usd,
        **_build_model_cost_fields(output.cost_source),
        **_build_token_usage_fields(output.cost_source),
    }
    if provider:
        inner["provider"] = provider
        inner["via_provider"] = bool(via_provider)
    _set_envelope_sentinels(inner, output, ("output_json",))
    inner["agent_stdout"] = output.agent_stdout
    inner["agent_stderr"] = output.agent_stderr
    inner["stdout_length"] = output.stdout_length
    inner["stderr_length"] = output.stderr_length
    if output.stdout_truncated:
        inner["stdout_truncated"] = True
    _set_envelope_sentinels(inner, output, ("stdout_artifact", "stderr_artifact"))
    _set_envelope_sentinels(inner, output, ("changed_files", "pr_url", "agent_status", "agent_outcome"))
    if output.stall_reason is not _UNSET and output.stall_reason:
        inner["stall_reason"] = output.stall_reason
    if output.sandbox_session_lost is not _UNSET and output.sandbox_session_lost:
        inner["sandbox_session_lost"] = True
    # FAR-800: surface managed workspace-input drift detection on the envelope.
    # Left at the ``_UNSET`` sentinel when no workspace inputs were configured,
    # so the key set is unchanged for every other node type.
    _set_envelope_sentinels(
        inner,
        output,
        (
            "error_type",
            "error_message",
            "sandbox_id",
            "sandbox_log_tail",
            "workspace_drift",
            "workspace_drift_detected",
        ),
    )
    if output.modulo_synthetic_failure:
        inner[SYNTHETIC_FAILURE_MARKER] = True
        # Dual-write: an older release may finalize a run this release wrote,
        # and it reads only the legacy key. Both are persisted until R3.
        for _legacy_marker in LEGACY_SYNTHETIC_FAILURE_MARKERS:
            inner[_legacy_marker] = True
    inner["attempt_key"] = output.attempt_key
    # FAR-1780: type every agent-claimed datum in the envelope ``reported``
    # under the ONE envelope ``provenance`` key (a per-datum map) — the
    # extracted cost/token fields, the verbatim ``output_json`` and the LLM
    # extraction keys. Engine-observed keys stay unstamped. The stamp rides
    # BOTH views: the full artifact output AND the reduced telemetry view
    # (and, after the P1b split, ``node_telemetry_json``), so every surface
    # rendering or persisting a BYO value sees its class.
    reported = _sandbox_reported_datum_provenance(inner, output, sandbox_mode=sandbox_mode)
    if reported:
        inner[PROVENANCE_KEY] = reported

    # The pure return for sandbox_agent is output_json (from the artifact)
    pure_return = output.output_json if output.output_json is not _UNSET else None

    # The new-format telemetry channel is the exhaustive ``inner`` field set
    # minus the pure return (``output_json``). The comprehension already
    # carries every other key — including the ``excluded`` ones — so no
    # follow-up ``telemetry.update`` is needed (an earlier one re-added the
    # same values as a dead no-op).
    telemetry = {k: v for k, v in inner.items() if k != "output_json"}

    # ``excluded`` names the keys the LEGACY outer view omits; it is unused by
    # the new-format return below.
    excluded = frozenset(("output_json", "exit_code")) | exclude_from_output

    if legacy_format:
        # Legacy format: {artifacts: [...], output: outer}
        outer = {key: value for key, value in inner.items() if key not in excluded}
        return {
            "artifacts": [{"node_id": node_id, "status": output.status, "output": inner}],
            "output": outer,
        }

    # New split format: {output: pure_return, telemetry: telemetry}. The
    # ``artifacts`` accumulator rides alongside so LangGraph's state reducer
    # still concatenates this node into ``state["artifacts"]`` (gate-eval
    # resolution, ancestor ref folding, evidence probes) — see the docstring.
    return {
        "output": pure_return,
        "telemetry": telemetry,
        "artifacts": [{"node_id": node_id, "status": output.status, "output": inner}],
    }


def _build_sandbox_envs(
    *,
    run_id: str,
    pipeline_id: str,
    org_id: str,
    input_json: str,
    sandbox_mode: str,
    env_vars_extra: dict[str, str],
    runner_bindings: dict[str, str] | None = None,
) -> dict[str, str]:
    """Compose the sandbox envs dict: system env vars FIRST, then ``**env_vars_extra`` LAST.

    The ordering is DELIBERATE (AGENTS.md b0c4bde97): pipelines must be able to
    override system defaults for identity separation (e.g. the PR Reviewer
    injects its own farna-reviewbot PAT via ``env_vars_extra``). Script mode
    does NOT auto-inject the long-lived host credentials (opencode API key /
    GitHub PAT) — a script only gets what the pipeline passes explicitly.

    Precedence (DELIBERATE, FAR-592 / D6): profile secrets < runner bindings <
    node ``env_vars_extra`` — THE NODE WINS. ``runner_bindings`` (per-agent
    Model Backend credential injections) merge AFTER the profile/host creds
    but BEFORE the node's ``env_vars_extra``:

    1. FARNA_CONTROL_* system vars (reserved — set exactly once here).
    2. Profile/host standing credentials (host API key / GitHub PAT).
    3. Per-agent model-backend runner bindings (decrypt at provision).
    4. Node ``env_vars_extra`` — the sanctioned override; the reviewbot's
       ``GITHUB_TOKEN`` override keeps working because this layer merges LAST.
    """
    sandbox_envs: dict[str, str] = {
        "FARNA_CONTROL_RUN_ID": run_id,
        "FARNA_CONTROL_PIPELINE_ID": pipeline_id,
        "FARNA_CONTROL_ORG_ID": org_id,
        "FARNA_CONTROL_INPUT_PAYLOAD": input_json,
    }
    if sandbox_mode != "script":
        sandbox_envs["FARNA_CONTROL_OPENCODE_API_KEY"] = os.environ.get("FARNA_CONTROL_OPENCODE_API_KEY", "")
        sandbox_envs["GITHUB_TOKEN"] = os.environ.get("GITHUB_DOGFOOD_PAT_ALL", "") or os.environ.get("GITHUB_DOGFOOD_PAT_WR", "") or os.environ.get("GITHUB_TOKEN", "")
    if runner_bindings:
        sandbox_envs.update(runner_bindings)
    sandbox_envs.update(env_vars_extra)
    return sandbox_envs


async def _resolve_sandbox_git_content_config(config: _SandboxNodeConfig) -> _SandboxNodeConfig:
    """FAR-220: replace whole-field git content refs with their pinned content.

    Runs at the agent_command rendering point BEFORE dispatch, so every
    provider path (Bundled Runner, legacy E2B) receives resolved fields:

    * a non-ref field passes through untouched (zero cost for inline content);
    * a pinned ``git+<repo>@<sha>#<path>`` ref is fetched at that exact commit
      and the file content replaces the ref (the fetched content then flows
      through the normal Jinja render for llm mode / verbatim for script mode);
    * an UNPINNED ref or a fetch failure raises a typed
      :class:`GitContentRefError` / :class:`GitContentFetchError` — fail
      closed: the node errors with an observed message instead of dispatching
      the raw ref string to the agent;
    * a command that is NOT itself a ref but CONTAINS a ``git+`` token raises
      :class:`GitContentRefError` (M1 fail-closed) — the joined string of a
      mixed ``agent_commands`` list would otherwise dispatch the raw ref
      literal to the shell. Defence in depth for save-gate bypasses (e.g. MCP
      ``update_pipeline_graph``). A prompt that merely MENTIONS ``git+``
      mid-string is legitimate inline text and is not affected: only the
      command field (the string executed by the shell) carries this check.

    The resolved pin (repo/sha/path) is logged by the resolver for audit; the
    pinned SHA itself is already resident in the run snapshot (graph-save
    validation rejects unpinned refs, and ``farna-control apply`` pins before write).
    """
    from farna.core.pipeline_engine.git_content import (
        GIT_CONTENT_PREFIX,
        GitContentRefError,
        is_git_content_ref,
        resolve_git_content_field,
    )

    prompt = config.agent_prompt_template
    command = config.agent_command
    # M1 fail-closed: a raw git+ token anywhere in the command that is not a
    # whole-field ref means a mixed/embedded ref would reach the shell as a
    # literal. Raise BEFORE any fetch so the error names the field without a
    # network round-trip.
    if GIT_CONTENT_PREFIX in command and not is_git_content_ref(command):
        msg = f"agent_command of sandbox_agent node {config.node_id!r} carries a {GIT_CONTENT_PREFIX} git content token but is not a whole-field git content ref — git content refs must be the whole field, not one command of several (got {command.strip()[:160]!r})"
        raise GitContentRefError(msg)
    if not (is_git_content_ref(prompt) or is_git_content_ref(command)):
        return config
    resolved_prompt = await resolve_git_content_field(
        prompt,
        node_id=config.node_id,
        field="agent_prompt",
    )
    resolved_command = await resolve_git_content_field(
        command,
        node_id=config.node_id,
        field="agent_command",
    )
    # ``dataclasses.replace`` already returns the concrete dataclass as far as
    # mypy is concerned, but SonarCloud's analyser only sees the stdlib's
    # ``_DataclassInstance`` return type (S5886/S5890). Cast for the analyser
    # and tell mypy the cast is deliberate.
    return cast(  # type: ignore[redundant-cast]
        _SandboxNodeConfig,
        _dc_replace(config, agent_prompt_template=resolved_prompt, agent_command=resolved_command),
    )


def _render_sandbox_prompt_and_command(  # NOSONAR S3776 - one inline Jinja render step; its per-arm except clauses are the documented legacy-command contract
    *,
    state: dict[str, Any],
    node_def: dict[str, Any],
    sandbox_mode: str,
    agent_command: str,
    agent_prompt_template: str,
    run_context: dict[str, Any],
    raw_input: Any,
    run_id: str,
    node_id: str,
) -> tuple[str, str] | dict[str, Any]:
    """Render the sandbox prompt + agent_command, or a ``skipped`` result.

    Returns ``(rendered_prompt, rendered_agent_command)`` on success, or the
    executor's ``skipped`` result dict when a template references missing input
    fields (the caller returns it verbatim). Behaviour is unchanged from the
    former in-body block; extracted from ``_sandbox_agent_impl`` only.
    """
    # FAR-436: context_scope — the sandbox agent's run_context VIEW (the keys
    # fed to the prompt + agent_command templates) is allowlist-gated to the
    # node's need-to-know set. Internal control keys are always preserved by
    # filter_run_context_scope (_CONTEXT_ALWAYS_KEPT). Absent scope = legacy.
    _node_cap = node_def.get("capability_scope") or {}
    scoped_run_context = filter_run_context_scope(run_context, _node_cap.get("context_scope"))
    scoped_state = dict(state)
    scoped_state["run_context"] = scoped_run_context

    # FAR-296 mode split: llm mode renders the prompt + agent_command through
    # the SandboxedEnvironment; script mode runs script_command VERBATIM —
    # no Jinja render of the command, no prompt, no template_vars.
    if sandbox_mode == "script":
        rendered_prompt: str = ""
        rendered_agent_command = agent_command
    else:
        # Validate the node's RESOLVED parameter dict before it reaches the
        # template (same gate as the agent path). Raised BEFORE the render's
        # TypeError->"skipped" handler, so a wrong-typed or missing required
        # value fails the node with a typed error instead of a skipped node that
        # reports exit code 0.
        guard_resolved_parameters(node_def, node_id=node_id)
        env = sandbox_jinja_environment()
        template_vars: dict[str, Any] = {
            "state": scoped_state,
            "run_context": scoped_run_context,
            "input": raw_input,
        }
        resolved = node_def.get("_resolved_parameters")
        if isinstance(resolved, dict):
            template_vars["parameter"] = resolved

        # FAR-1743 / ADR 037 rev 2 (EXPERIMENTAL): the top-level `{{ model }}`
        # template variable — the dedicated resolution channel. The value is
        # interpolated from the SNAPSHOT (baked `_resolved_model`), with the
        # run's frozen `_run_overrides.model` folded in pre-dispatch (run
        # override wins). Render is interpolation, NEVER resolution: no
        # registry read here, and `input.model` is neither read nor written
        # (caller input keeps its own meaning; provenance stays intact).
        # Reads the full run_context, not the context_scope-filtered view —
        # the fold-in is a product mechanism, not a user template key.
        _model_value = effective_model_template_value(node_def, run_context)
        if _model_value is not None:
            template_vars["model"] = _model_value
        elif node_def.get("model_class"):
            # Fail closed (D3) BEFORE any sandbox work: an opted-in node with
            # no resolved model must not render `{{ model }}` as empty and
            # dispatch a sandbox on a blank --model. The normal path bakes at
            # mint (fail-closed there); this backstop catches a snapshot whose
            # bake is missing (e.g. an edit-kind snapshot consumed by a run).
            raise ValueError(f"sandbox_agent node '{node_id}' declares model_class {node_def.get('model_class')!r} but no model was resolved at snapshot mint (no baked _resolved_model and no run-override model) — refusing to dispatch pre-sandbox (ADR 037 D3)")

        try:
            rendered_prompt = render_template(env, agent_prompt_template, context=template_vars, label="Prompt template")
        except TemplateRenderError as e:
            # Only a missing input reference degrades to an explicit skip; every
            # other typed render failure (bad syntax, a pathological template, or
            # the rendered-output cap) is a hard node failure.
            if not isinstance(e.cause, (jinja2.UndefinedError, TypeError)):
                raise
            _log.warning("Prompt template UndefinedError for run %s: %s", run_id, e)
            return {
                "status": "skipped",
                "summary": f"Skipped: prompt template references missing input fields ({e})",
                "agent_stdout": "",
                "agent_stderr": "",
                "exit_code": 0,
            }

        # Render agent_command through the same SandboxedEnvironment +
        # template vars as the prompt, so the LLM model (or any other
        # command flag) can be a per-run / per-parameter value (e.g.
        # ``--model {{ input.model }}`` for A/B testing). A command with NO
        # ``{{ }}`` templates renders to itself unchanged — backward
        # compatible with every existing pipeline.
        try:
            rendered_agent_command = render_template(env, agent_command, context=template_vars, label="agent_command template")
        except TemplateRenderError as e:
            if isinstance(e.cause, (jinja2.UndefinedError, TypeError)):
                _log.warning(
                    "agent_command template UndefinedError for run %s node %s: %s",
                    run_id,
                    node_id,
                    e,
                )
                return {
                    "status": "skipped",
                    "summary": f"Skipped: agent_command template references missing input fields ({e})",
                    "agent_stdout": "",
                    "agent_stderr": "",
                    "exit_code": 0,
                }
            if isinstance(e.cause, jinja2.TemplateSyntaxError):
                # Legacy commands that contain Jinja-like syntax without being
                # valid templates (e.g. ``${{ }}`` shell fragments or an unclosed
                # ``{{``) predate #1291 and must keep running verbatim.
                # Rendering them as templates would crash the run with an
                # uncaught TemplateSyntaxError.
                _log.warning(
                    "agent_command is not a valid template for run %s node %s; using verbatim: %s",
                    run_id,
                    node_id,
                    e,
                )
                rendered_agent_command = agent_command
            else:
                raise
        if not rendered_agent_command.strip():
            raise ValueError(f"sandbox_agent node '{node_id}' rendered agent_command is empty after template resolution — a sandbox agent cannot run an empty command")
    return rendered_prompt, rendered_agent_command


@dataclass(frozen=True)
class _SandboxExecContext:
    """The dispatch-wide bindings the sandbox exec helpers used to close over.

    ``_sandbox_agent_impl`` previously defined five nested async helpers
    (``_acquire_dispatch_marker``, ``_store_dispatch_marker_sandbox``,
    ``_store_script_lease``, ``_issue_run_credential_for_sandbox``,
    ``_clear_dispatch_marker``) that captured its locals by closure. They are
    hoisted to module level and take this frozen context instead, so the same
    values are passed explicitly.

    Field use per helper (each reads only this subset):
      * acquire        — session_factory, claim_lease, org_id, run_id, node_id, provider
      * store marker   — session_factory, claim_lease, org_id, run_id, attempt_key, provider
      * script lease   — session_factory, claim_lease, org_id, run_id, attempt_key, provider
      * run credential — session_factory, org_id, run_id, node_id, sandbox_timeout
      * clear marker   — session_factory, claim_lease, org_id, run_id

    ``attempt_key`` is the one LATE-BOUND field: it is produced by the fenced
    acquire inside the dispatch ``try`` and is ``None`` before that. The caller
    therefore rebuilds the context with ``_dc_replace`` the moment the acquire
    returns, which reproduces the former closure's late binding exactly (the
    two store helpers saw ``None`` only if the acquire never succeeded).
    """

    session_factory: Callable[..., Any] | None
    org_id: str
    run_id: str
    node_id: str
    claim_lease: str | None
    sandbox_timeout: int
    provider: str
    attempt_key: str | None = None


async def _exec_acquire_dispatch_marker(ctx: _SandboxExecContext) -> str | None:
    """D8 atomic dispatch gate + marker FAR-594: capacity check and the
    dispatch reservation commit in ONE transaction — own-row fenced lock,
    per-org advisory lock (flag-on), lock-free count over the
    running-only marker population, then the fenced marker UPDATE. The
    marker carries the tier (``provider``/``written_at``). Applied to
    EVERY sandbox_agent dispatch regardless of sandbox_mode (the
    pre-D8 script-only racy pre-gate is REPLACED by this).

    Returns the attempt key on success, ``None`` when denied
    (superseded / not running — no sandbox may be created). Raises
    :class:`SandboxCapacityExceededError` (retryable, ``capacity.org``)
    when at capacity or the lock degraded. Fail-open on any other DB
    error: the marker is still written best-effort in its own
    transaction, then the sandbox provisions.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    return await _sandbox_acquire_dispatch_marker(
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        node_id=ctx.node_id,
        provider=ctx.provider,
        via_provider=True,
    )


async def _exec_store_dispatch_marker_sandbox(
    sandbox_id_value: str | None,
    ctx: _SandboxExecContext,
) -> None:
    """Persist the real sandbox id onto the runs row after a successful create.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    await _sandbox_store_dispatch_marker_sandbox(
        sandbox_id_value,
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        attempt_key=ctx.attempt_key,
        provider=ctx.provider,
        via_provider=True,
    )


async def _exec_store_script_lease(ctx: _SandboxExecContext) -> None:
    """FAR-296 Phase 2 fencing lease: record the script-mode execution claim.

    Reuses the EXISTING ``runs.sandbox_dispatch_state`` machinery — no
    parallel lease store. Persists ``{"state": "script_executing",
    "attempt_key": ...}`` IMMEDIATELY BEFORE ``sandbox.commands.run``, so
    the durable marker proves "the script PROCESS started (execution
    claimed, completion marker pending)". Fenced on the claim token +
    status so a superseded original cannot stamp a lease on a successor's
    row. Fail-open (no session factory / claim lease / org) — the lease
    is a safety backstop, never a correctness dependency.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    await _sandbox_store_script_lease(
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        attempt_key=ctx.attempt_key,
        provider=ctx.provider,
        via_provider=True,
    )


async def _exec_issue_run_credential_for_sandbox(
    ctx: _SandboxExecContext,
) -> IssuedRunCredential | None:
    """Issue a short-TTL run-scoped credential for this sandbox FAR-1690 A1.

    Returns the issued credential handle (secret + issuance provenance), or
    None when issuance is unavailable/failed (fail-open — the sandbox runs
    without the key rather than failing the dispatch). The raw secret is
    returned to the caller only, which injects it into the sandbox envs —
    it is NEVER logged, checkpointed, or placed in LangGraph state.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    return await _sandbox_issue_run_credential_for_sandbox(
        session_factory=ctx.session_factory,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
        node_id=ctx.node_id,
        sandbox_timeout=ctx.sandbox_timeout,
    )


async def _exec_clear_dispatch_marker(ctx: _SandboxExecContext) -> None:
    """Fenced marker clear — only when the claim token still matches.

    A superseded original (token rotated by a successor) must not clear
    the successor's dispatch marker / sandbox id.

    Hoisted from ``_sandbox_agent_impl``; the former closure locals arrive
    as ``ctx``.
    """
    await _sandbox_clear_dispatch_marker(
        session_factory=ctx.session_factory,
        claim_lease=ctx.claim_lease,
        org_id=ctx.org_id,
        run_id=ctx.run_id,
    )


@dataclass
class _SandboxDispatchState:
    """Mutable per-dispatch state threaded through the sandbox phase split.

    ``_sandbox_agent_impl`` used to run its whole dispatch body as one 2,299-line
    ``try`` block with the dispatch state in plain locals (the FAR-1315 pre-bind
    pattern). The phases are now separate coroutines, so this object carries
    that state instead.

    Every phase binds the locals it needs from ``_state`` at its top and writes
    them back in a ``finally``. That reproduces the former locals EXACTLY: a
    phase that raises part-way through still leaves every value it had already
    assigned visible to ``_sandbox_agent_impl``'s ``except`` / ``finally`` arms,
    which is what the FAR-228 / FAR-704 / FAR-1315 recovery paths depend on.
    """

    exec_ctx: _SandboxExecContext
    # --- phases A-E (_sandbox_prepare_dispatch)
    attempt_key: str | None = None
    dispatch_marker_set: bool = False
    runner_bindings: dict[str, str] = field(default_factory=dict)
    resolved_workspace_inputs: list[Any] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    egress_resolved: Any = None
    # --- phases F-J (_sandbox_provision_and_materialise)
    sandbox: Any = None
    sandbox_id: str | None = None
    dispatch_provider: Any = None
    node_schema_profile: Any = None
    # --- phases K-M (_sandbox_apply_policy_and_exec)
    artifact_writer: Any = None
    streaming_writer_instance: Any = None
    bridge_server: Any = None
    gh_guard_install_status: str | None = None
    script_lease_claimed: bool = False
    stall_reason: str | None = None
    drain_fn: Any = None
    drift_results: list[Any] = field(default_factory=list)
    # --- phases N-T (_sandbox_interpret_result) — read by phase U and by the
    # outer handlers, exactly as the former locals were.
    elapsed: float = 0.0
    exit_code: int = -1
    stdout_len: int = 0
    stderr_len: int = 0
    stdout_truncated: bool = False
    agent_stdout: str = ""
    agent_stderr: str = ""
    agent_stdout_raw: str = ""
    agent_stderr_raw: str = ""
    output_json: Any = None
    pr_url: str = ""
    cost_estimate_usd: float = 0.0


def _sandbox_capture_output_streams(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    cmd_result: Any,
    start_time: float,
    drained_chunks: list[str],
    stdout_cap: int,
) -> None:
    """Phase N: exit code, raw stream capture, redaction and truncation flags.

    Extracted from ``_sandbox_interpret_result`` FAR-310 hardening wave 3.
    Redaction happens BEFORE truncation FAR-792 so the credential-scrubbing
    pass sees the full stream.

    Owns (binds from ``_state``, publishes back in ``finally``): ``elapsed``,
    ``exit_code``, ``stdout_len``, ``stderr_len``, ``stdout_truncated``,
    ``agent_stdout``, ``agent_stderr``, ``agent_stdout_raw``,
    ``agent_stderr_raw``.
    """
    elapsed: float = _state.elapsed
    exit_code: int = _state.exit_code
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    stdout_truncated: bool = _state.stdout_truncated
    agent_stdout: str = _state.agent_stdout
    agent_stderr: str = _state.agent_stderr
    agent_stdout_raw: str = _state.agent_stdout_raw
    agent_stderr_raw: str = _state.agent_stderr_raw
    _stdout_cap = stdout_cap
    try:
        elapsed = time.monotonic() - start_time
        exit_code = getattr(cmd_result, "exit_code", -1)
        # The redirected log file is the process's real stdout — prefer the
        # drained content (which also survives a timeout where cmd_result is
        # None and would otherwise surface EMPTY output), falling back to the
        # SDK's captured stream for non-redirected (legacy) paths.
        agent_stdout_raw = "".join(drained_chunks) or (getattr(cmd_result, "stdout", "") or "")
        agent_stderr_raw = getattr(cmd_result, "stderr", "") or ""
        _stdout_len = len(agent_stdout_raw)
        _stderr_len = len(agent_stderr_raw)
        # FAR-792: redact BEFORE truncation so credential-scrubbing sees the
        # full stream, then slice to the node's effective retention cap.
        agent_stdout = _redact_raw_output(agent_stdout_raw)[:_stdout_cap]
        agent_stderr = _redact_raw_output(agent_stderr_raw)[:_stdout_cap]
        stdout_truncated = _stdout_len > _stdout_cap
        if stdout_truncated or _stderr_len > _stdout_cap:
            _log.warning(
                "sandbox_agent.stdout_stderr_truncated",
                extra={
                    "node_id": node_id,
                    "run_id": run_id,
                    "retention_cap_bytes": _stdout_cap,
                    "stderr_truncated": _stderr_len > _stdout_cap,
                    "stdout_length": _stdout_len,
                    "stderr_length": _stderr_len,
                },
            )
    finally:
        _state.elapsed = elapsed
        _state.exit_code = exit_code
        _state.stdout_len = _stdout_len
        _state.stderr_len = _stderr_len
        _state.stdout_truncated = stdout_truncated
        _state.agent_stdout = agent_stdout
        _state.agent_stderr = agent_stderr
        _state.agent_stdout_raw = agent_stdout_raw
        _state.agent_stderr_raw = agent_stderr_raw


async def _sandbox_read_output_json(
    _state: _SandboxDispatchState,
    *,
    cmd_result: Any,
    node_id: str,
    command_error: str,
    sandbox_timeout: int,
    start_time: float,
    _resolved_provider: str,
) -> tuple[str, str]:
    """Phase O: read and parse ``output.json`` from the sandbox.

    Extracted from ``_sandbox_interpret_result`` FAR-310 hardening wave 3.
    Owns ``output_json`` (published back in ``finally``); returns the raw file
    content and the read-error detail the later phases retain as evidence.
    """
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    exit_code: int = _state.exit_code
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    output_json: Any = _state.output_json
    raw_output: str = ""
    output_read_error: str = ""
    try:
        if cmd_result is not None:
            try:
                _remaining_after_cmd = max(_OUTPUT_READ_TIMEOUT, sandbox_timeout - (time.monotonic() - start_time))
                raw_output = await asyncio.wait_for(
                    _provider_seams._read_file_via_provider(
                        _sandbox_id,
                        "/home/user/output.json",
                        provider_type=_resolved_provider,
                        borrowed_provider=_dispatch_provider,
                    ),
                    timeout=_remaining_after_cmd,
                )
                output_json = json.loads(raw_output)
            except asyncio.CancelledError:
                raise
            except Exception as _read_exc:
                output_read_error = f"{type(_read_exc).__name__}: {str(_read_exc)[:_MAX_ERROR_MSG]}"
                _log.info(
                    "sandbox_agent.no_output_json",
                    extra={
                        "node_id": node_id,
                        "exit_code": exit_code,
                        "command_error": command_error,
                        "output_read_error": output_read_error,
                        "stdout_length": _stdout_len,
                        "stderr_length": _stderr_len,
                        "sandbox_id": _sandbox_id,
                    },
                )
    finally:
        _state.output_json = output_json
    return raw_output, output_read_error
