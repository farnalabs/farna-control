"""Sandbox-agent interpretation/schema/status/envelope cluster moved from :mod:`node_runner` FAR-3163).

Moved verbatim out of :mod:`node_runner` (slice 9 cut 4): the sandbox result
interpretation phase helpers - output-schema validation and its terminal
schema-failure arm, status/cost derivation, the interpretation phase shell,
output span emission and terminal-envelope assembly - together with the
coupled types they build and read (``_SandboxInterpretation`` and the three
request bundles), the script-mode terminal ``ScriptFailedError``, the artifact
writer finalisation helper the terminal arms call, and the shared output-schema
validation/enforcement-record helpers (``_validate_against_schema``,
``_build_error_enforcement_record``, ``_persist_enforcement_record_best_effort``
and ``OutputSchemaValidationError``).

No behaviour change: output-schema validation and schema-failure handling,
status/cost derivation, interpretation result mapping, output span emission,
and final-envelope assembly (sentinels, artifact writes, delivery markers,
reported-vs-observed provenance) are verbatim the code that lived in
:mod:`node_runner` and must stay that way.

Dependency direction: this module imports only ``farna.core`` boundaries and
sibling modules (including :mod:`sandbox_agent.execution`) and never from
:mod:`node_runner` - that would reintroduce the cycle this extraction exists
to remove. ``node_runner`` re-imports and re-exports every name here, so its
intra-module references and the test monkeypatch strings that target
``...node_runner.<name>`` keep resolving for call sites that stay in
``node_runner``.
"""

import asyncio
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

if TYPE_CHECKING:
    from farna.core.artifacts.writer import ArtifactWriter

from farna.core.pipeline_engine import node_provider_seams as _provider_seams
from farna.core.pipeline_engine.node_cost import _compute_sandbox_cost
from farna.core.pipeline_engine.node_markers import (
    _normalize_marker_text,
    _RawOutputMarkerRequest,
    _retain_raw_output_marker,
    _source_contains_delivery_sentinel,
)
from farna.core.pipeline_engine.node_runner_common import (
    _log,
    _redact_raw_output,
)
from farna.core.pipeline_engine.node_sandbox_commands import (
    _MAX_OTEL_LOG_ATTR,
    _UNSET,
    _build_sandbox_node_envelope,
    _build_schema_failure_message,
    _emit_script_span_event,
    _is_sandbox_session_lost_echo,
    _SandboxNodeOutput,
)
from farna.core.pipeline_engine.sandbox_agent.execution import (
    ScriptBudgetKilledError,
    ScriptInvalidOutputError,
    ScriptModeError,
    _is_script_post_claim_fault,
    _persist_full_stderr_artifact,
    _persist_full_stdout_artifact,
    _raise_on_runner_wrapper_error,
    _sandbox_capture_output_streams,
    _sandbox_derive_command_error,
    _sandbox_read_output_json,
    _sandbox_reject_unusable_output,
    _SandboxDispatchState,
    _script_budget_killed_message,
)
from farna.core.pipeline_engine.sandbox_errors import SandboxNodeFailedError
from farna.db.rls import set_rls_org


class ScriptFailedError(ScriptModeError):
    """The script-mode sandbox failed after the process started (post-claim).

    Raised for a non-zero exit / missing output AFTER the script process
    started — maps to the never-retryable ``script.failed`` code. Re-dispatching
    is forbidden (exactly-once).
    """


class OutputSchemaValidationError(ValueError):
    """A node's output failed validation against its output_schema_json.

    Raised by ``_validate_against_schema`` for manual-node resume output and
    agent-node output. The executor maps this to the domain-specific
    ``schema_validation_failure`` error code (§8.9 error table — "The output
    did not match the expected format.") instead of a raw ``ValueError``.

    FAR-902 (D3): the terminal-failure paths (strict repair exhausted / native
    decode failure, and the lenient required-field violation) must still
    produce an enforcement record BEFORE the node is terminalized.  The
    terminal ``outcome`` and the failing ``validation_errors`` are carried on
    the exception so a caller's ``except`` arm can build and persist that
    record without changing the ``ValueError`` contract.
    """

    def __init__(
        self,
        message: str = "",
        *,
        outcome: str | None = None,
        validation_errors: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.validation_errors = validation_errors or []
        # Populated by the caller (``_finalize_node_result``) when it builds the
        # FAR-902 enforcement record for this terminal failure; the persist site
        # extracts it, writes it, then re-raises this exception unchanged.
        self.enforcement_record: dict[str, Any] | None = None


def _build_error_enforcement_record(
    exc: BaseException,
    *,
    resolved_profile: str | None,
    native_output: bool,
    repair_info: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """FAR-902 (D3): build the enforcement record for a terminal validation error.

    ``_validate_against_schema`` raises ``OutputSchemaValidationError`` on the
    strict-terminal (repair exhausted / native decode failure) and lenient
    required-field-violation paths.  The raised exception carries the terminal
    ``outcome`` and the failing ``validation_errors`` so the record can still
    be built and persisted BEFORE the node is terminalized.

    Returns ``None`` when *exc* carries no outcome (e.g. an unrelated
    ``ValueError``), so callers can persist unconditionally.
    """
    outcome = getattr(exc, "outcome", None)
    if outcome is None:
        return None
    from farna.core.pipeline_engine.schema_enforcement import build_enforcement_record

    _info = repair_info or {}
    return build_enforcement_record(
        outcome=outcome,
        resolved_profile=resolved_profile,
        native_output=native_output,
        repair_attempts=_info.get("repair_attempts", 0),
        wasted_attempts=_info.get("wasted_attempts", 0),
        validation_errors=getattr(exc, "validation_errors", None),
    )


async def _persist_enforcement_record_best_effort(
    enforcement_record: dict[str, Any] | None,
    *,
    session_factory: Any,
    run_id: Any,
    org_id: Any,
    node_id: str,
    attempt_key: str | None,
) -> None:
    """FAR-902 (D3): persist a schema enforcement record, never failing the node.

    Shared by the standard agent path and the sandbox path, on BOTH the
    success and the terminal-validation-failure arms, so the record is written
    before terminalization regardless of outcome.  Persistence is best-effort:
    any error is logged and swallowed (``CancelledError`` is re-raised so
    cancellation semantics are preserved).
    """
    if enforcement_record is None or not attempt_key or session_factory is None or run_id is None or org_id is None:
        return
    try:
        from farna.db.crud.run_node_outputs import persist_schema_enforcement_record

        async with session_factory() as _ef_session, _ef_session.begin():
            await set_rls_org(_ef_session, uuid.UUID(str(org_id)))
            await persist_schema_enforcement_record(
                _ef_session,
                run_id=uuid.UUID(str(run_id)),
                organisation_id=uuid.UUID(str(org_id)),
                node_id=node_id,
                attempt_key=attempt_key,
                enforcement_record=enforcement_record,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "schema_enforcement.persist_failed",
            extra={"node_id": node_id},
        )


async def _finalize_artifact_writer(
    writer: "ArtifactWriter | None",
    *,
    session_factory: Any,
    run_id: str,
    org_id: str,
    node_id: str,
    attempt_key: str | None,
) -> None:
    """FAR-582: finalize and persist artifact pointers (best-effort, never fatal)."""
    if writer is None or not writer.enabled or not attempt_key:
        return
    try:
        pointers = writer.finalize()
        if pointers and session_factory:
            from farna.db.crud.run_node_outputs import persist_artifact_pointers

            async with session_factory() as session, session.begin():
                await persist_artifact_pointers(
                    session,
                    run_id=uuid.UUID(run_id),
                    organisation_id=uuid.UUID(org_id),
                    node_id=node_id,
                    attempt_key=attempt_key,
                    pointers=pointers,  # type: ignore[arg-type]  # ArtifactPointer is a dict subclass
                )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "sandbox_agent.artifact_finalize_failed",
            extra={"node_id": node_id, "run_id": run_id},
        )


class _SandboxInterpretation(NamedTuple):
    """What result interpretation hands to envelope assembly (N-T → U)."""

    status: str
    result_summary: str
    changed_files: list[str]
    agent_status: str | None
    agent_outcome: str | None
    sandbox_session_lost: bool


@dataclass(frozen=True)
class _SandboxSchemaValidationRequest:
    """The phase S inputs ``_sandbox_validate_output_schema`` consumes.

    Grouped into one immutable request so the phase helper takes the shared
    ``_state`` plus this bundle instead of a long keyword-only parameter list
    (Sonar S107). Field names and order mirror the former parameters exactly
    and the call site builds it from the same locals, so every value passed is
    unchanged.
    """

    output_json: Any
    node_id: str
    run_id: str
    org_id: str
    session_factory: Callable[..., Any] | None
    sandbox_mode: str
    output_schema_json: dict[str, Any] | None
    schema_id: str
    schema_version: int
    schema_validator_mode: str
    start_time: float
    delivery_sentinel: str | None
    stdout_cap: int
    raw_output: str
    _resolved_provider: str


async def _sandbox_validate_output_schema(
    _state: _SandboxDispatchState,
    request: _SandboxSchemaValidationRequest,
) -> None:
    """Phase S: validate the parsed output against the node's declared schema.

    Extracted from ``_sandbox_interpret_result`` in the FAR-310 hardening wave 3.
    Persists the enforcement record (best-effort), and on a strict-mode failure
    finalises artifacts, retains the raw evidence and raises the same terminal
    error the pre-split body raised (script mode: ``ScriptInvalidOutputError``;
    LLM mode: retryable ``SandboxNodeFailedError``).

    Owns ``elapsed`` and ``cost_estimate_usd`` on the failure path (published
    back in ``finally``), exactly as the pre-split body assigned them before
    raising.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged.
    """
    output_json = request.output_json
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    session_factory = request.session_factory
    sandbox_mode = request.sandbox_mode
    output_schema_json = request.output_schema_json
    schema_id = request.schema_id
    schema_version = request.schema_version
    schema_validator_mode = request.schema_validator_mode
    start_time = request.start_time
    delivery_sentinel = request.delivery_sentinel
    stdout_cap = request.stdout_cap
    raw_output = request.raw_output
    _resolved_provider = request._resolved_provider
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    attempt_key: str | None = _state.attempt_key
    _node_schema_profile: Any = _state.node_schema_profile
    elapsed: float = _state.elapsed
    _cost_estimate_usd: float = _state.cost_estimate_usd
    _stdout_cap = stdout_cap
    try:
        # FIX C: validate ANY output against non-empty schema (not just dicts)
        if isinstance(output_schema_json, dict) and output_schema_json:
            # FIX B: sandbox path — no synchronous repair invoke available
            # (run_repair_loop calls invoke synchronously; sandbox APIs are
            # async). Strict-mode validation failures are terminal with no
            # auto-repair — documented hard-fail for this path.
            _sandbox_repair_invoke_fn = None

            from farna.core.pipeline_engine.schema_enforcement import build_enforcement_record

            # FAR-902: repair stats for the enforcement record.  Initialised
            # BEFORE the try so the terminal-failure arm can still read it.
            _sandbox_repair_info: dict[str, int] = {}
            try:
                # FAR-899: use real JSON Schema validation with mode support
                # FAR-902: collect repair stats for the enforcement record.
                _val_outcome, _val_errors, _ = _validate_against_schema(
                    output_json,
                    output_schema_json,
                    mode=schema_validator_mode,
                    schema_id=schema_id,
                    schema_version=schema_version,
                    _repair_invoke_fn=_sandbox_repair_invoke_fn,
                    _repair_info=_sandbox_repair_info,
                )
                # FIX H: log the validation outcome for observability
                # FAR-902: persist the enforcement record BEFORE terminalization.
                # Best-effort: a persistence failure must NEVER fail the node.
                # FAR-902: native_output is False for the sandbox path — the
                # sandbox runs a CLI (opencode) that returns raw text; Modulo
                # validates post-hoc, never via the provider's native channel.
                await _persist_enforcement_record_best_effort(
                    build_enforcement_record(
                        outcome=_val_outcome,
                        resolved_profile=_node_schema_profile if isinstance(_node_schema_profile, str) else None,
                        native_output=False,
                        repair_attempts=_sandbox_repair_info.get("repair_attempts", 0),
                        wasted_attempts=_sandbox_repair_info.get("wasted_attempts", 0),
                        validation_errors=_val_errors,
                    ),
                    session_factory=session_factory,
                    run_id=run_id,
                    org_id=org_id,
                    node_id=node_id,
                    attempt_key=attempt_key,
                )
            except ValueError as _schema_exc:
                await _sandbox_fail_schema_validation(
                    _state,
                    _schema_exc,
                    _SandboxSchemaFailureRequest(
                        output_json=output_json,
                        node_id=node_id,
                        run_id=run_id,
                        org_id=org_id,
                        session_factory=session_factory,
                        sandbox_mode=sandbox_mode,
                        start_time=start_time,
                        delivery_sentinel=delivery_sentinel,
                        stdout_cap=stdout_cap,
                        raw_output=raw_output,
                        _resolved_provider=_resolved_provider,
                        _sandbox_repair_info=_sandbox_repair_info,
                        _node_schema_profile=_node_schema_profile,
                    ),
                )
    finally:
        _state.elapsed = elapsed
        _state.cost_estimate_usd = _cost_estimate_usd


@dataclass(frozen=True)
class _SandboxSchemaFailureRequest:
    """The inputs ``_sandbox_fail_schema_validation`` consumes.

    Grouped into one immutable request so the terminal arm takes the shared
    ``_state``, the caught ``ValueError`` and this bundle instead of a long
    keyword-only parameter list (Sonar S107). Field names and order mirror the
    former parameters exactly and the call site builds it from the same locals,
    so every value passed is unchanged.
    """

    output_json: Any
    node_id: str
    run_id: str
    org_id: str
    session_factory: Callable[..., Any] | None
    sandbox_mode: str
    start_time: float
    delivery_sentinel: str | None
    stdout_cap: int
    raw_output: str
    _resolved_provider: str
    _sandbox_repair_info: dict[str, int]
    _node_schema_profile: Any


async def _sandbox_fail_schema_validation(
    _state: _SandboxDispatchState,
    _schema_exc: ValueError,
    request: _SandboxSchemaFailureRequest,
) -> NoReturn:
    """Terminal arm of a strict output-schema validation failure.

    Extracted from ``_sandbox_validate_output_schema`` in the FAR-310 hardening
    wave 3. Persists the terminal-failure enforcement record BEFORE the node
    is terminalized, finalises artifacts, retains the raw evidence and raises
    the exact terminal error the pre-split body raised (script mode:
    ``ScriptInvalidOutputError``; LLM mode: retryable
    ``SandboxNodeFailedError``).

    Owns ``elapsed``/``cost_estimate_usd`` (published back in ``finally``),
    exactly as the pre-split body assigned them before raising.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged.
    """
    output_json = request.output_json
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    session_factory = request.session_factory
    sandbox_mode = request.sandbox_mode
    start_time = request.start_time
    delivery_sentinel = request.delivery_sentinel
    stdout_cap = request.stdout_cap
    raw_output = request.raw_output
    _resolved_provider = request._resolved_provider
    _sandbox_repair_info = request._sandbox_repair_info
    _node_schema_profile = request._node_schema_profile
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    attempt_key: str | None = _state.attempt_key
    _script_lease_claimed: bool = _state.script_lease_claimed
    _artifact_writer = _state.artifact_writer
    agent_stdout_raw: str = _state.agent_stdout_raw
    agent_stderr_raw: str = _state.agent_stderr_raw
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    exit_code: int = _state.exit_code
    elapsed: float = _state.elapsed
    _cost_estimate_usd: float = _state.cost_estimate_usd
    _stdout_cap = stdout_cap
    try:
        _log.exception(
            "sandbox_agent.schema_validation_failed",
            extra={"node_id": node_id},
        )
        # FAR-902 (D3): persist the terminal-failure enforcement record
        # BEFORE the node is terminalized (the raw-output marker,
        # artifact finalization, and the terminal raise below).
        await _persist_enforcement_record_best_effort(
            _build_error_enforcement_record(
                _schema_exc,
                resolved_profile=_node_schema_profile if isinstance(_node_schema_profile, str) else None,
                native_output=False,
                repair_info=_sandbox_repair_info,
            ),
            session_factory=session_factory,
            run_id=run_id,
            org_id=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
        )
        if _is_script_post_claim_fault(sandbox_mode, _script_lease_claimed):
            # FAR-296 Phase 2 stage-split (2): the script PROCESS
            # started (lease claimed) and its output failed schema
            # validation — post-claim, TERMINAL (never retryable).
            # Raise a ScriptModeError subclass (not the shared
            # OutputSchemaValidationError) so the fault surfaces
            # under the never-retryable ``script.invalid_output``
            # code and is excluded from ``failure`` retries. The
            # generic ``schema_validation_failure`` code is SHARED
            # with LLM-mode/manual paths and must stay retryable.
            raise ScriptInvalidOutputError(f"Script-mode output failed schema validation for node '{node_id}': {_schema_exc}") from None
        elapsed = time.monotonic() - start_time
        _cost_estimate_usd = _compute_sandbox_cost(elapsed, output_json)
        # FAR-582: finalize artifacts before the node terminates on the
        # schema-failure path (both the old envelope return and the
        # FAR-780 retryable raise below need consistent artifact state).
        await _finalize_artifact_writer(
            _artifact_writer,
            session_factory=session_factory,
            run_id=run_id,
            org_id=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
        )
        # FAR-780 (E2B parity — mirrors the bundled runner): an
        # llm-mode output that violates the node's DECLARED output
        # contract (a missing schema-required field such as pr_url)
        # must fail RETRYABLY so runtime_retry re-dispatches the node
        # in a fresh sandbox. The previous synthetic ``status="failed"``
        # envelope (modulo_synthetic_failure=True) completed the node
        # non-retryably: the run proceeded to a blocking check
        # (check.blocked) with the sandbox destroyed and tokens burned,
        # and the retryable ``sandbox.no_output_json`` path never
        # fired. The raw agent evidence is retained via the raw-output
        # marker exactly as the no-output path above (the union of the
        # output.json file content and the captured stdout), and the
        # E2B log tail is fetched while the sandbox is STILL ALIVE —
        # the finally block kills it next.
        _schema_raw_parts = [p for p in (_normalize_marker_text(raw_output), agent_stdout_raw) if p]
        await _retain_raw_output_marker(
            session_factory,
            _RawOutputMarkerRequest(
                run_id=run_id,
                org_id_raw=org_id,
                node_id=node_id,
                attempt_key=attempt_key,
                summary=("Sandbox agent output failed declared output schema validation — raw output retained"),
                source="\n".join(_schema_raw_parts),
                parse_error=str(_schema_exc),
                exit_code=exit_code,
                stdout_length=_stdout_len,
                stderr_length=_stderr_len,
                delivery_sentinel=delivery_sentinel,
                max_artifact_bytes=_stdout_cap,
            ),
        )
        _schema_log_tail = await _provider_seams._read_diagnostic_log_tail_via_provider(_sandbox_id, max_bytes=6000, provider_type=_resolved_provider, borrowed_provider=_dispatch_provider)
        raise SandboxNodeFailedError(
            _build_schema_failure_message(
                schema_exc=str(_schema_exc),
                sandbox_id=_sandbox_id,
                stdout_raw=agent_stdout_raw,
                stderr_raw=agent_stderr_raw,
                log_tail=_schema_log_tail,
            ),
            node_id=node_id,
        ) from None
    finally:
        _state.elapsed = elapsed
        _state.cost_estimate_usd = _cost_estimate_usd


async def _sandbox_derive_status(  # NOSONAR S3776 - one status/cost derivation step; the script vs llm envelope arms are a single documented verdict contract
    _state: _SandboxDispatchState,
    *,
    output_json: Any,
    command_error: str,
    watchdog: Any,
    sandbox_mode: str,
    node_id: str,
) -> _SandboxInterpretation:
    """Phase T: status, summary, agent verdict and cost derivation.

    Extracted from ``_sandbox_interpret_result`` in the FAR-310 hardening wave 3.
    Owns ``pr_url`` and ``cost_estimate_usd`` (published back in ``finally``)
    and returns the interpretation envelope the caller passes on to phase U.
    """
    exit_code: int = _state.exit_code
    elapsed: float = _state.elapsed
    pr_url: str = _state.pr_url
    _cost_estimate_usd: float = _state.cost_estimate_usd
    try:
        status: str = "completed" if exit_code == 0 else "failed"
        result_summary: str = ""
        changed_files: list[str] = []
        pr_url = ""
        # A1 elevation input (agent-failure UX, phase 1): surface the
        # agent's RAW verdict from output.json VERBATIM — never derived from
        # exit_code. Missing / non-string values degrade to None so a
        # missing status can never look like a false "complete".
        agent_status: str | None = None
        agent_outcome: str | None = None
        # FAR-227: the E2B wrapper's fallback echo for a dead opencode
        # session is NOT an agent verdict — the agent never wrote it. Detect
        # the placeholder, suppress the fabricated ``agent_status="failed"``
        # (which A1-elevates to non-retryable ``agent.failed``), and stamp a
        # distinct marker the executor routes to retryable
        # ``sandbox.no_output_json`` instead. The summary is preserved so the
        # failure detail stays visible.
        sandbox_session_lost: bool = False

        if sandbox_mode == "script":
            # FAR-296 Phase 2 stage-split (2): a non-zero exit AFTER the
            # script process started (the fencing lease is claimed) is a
            # POST-CLAIM fault — TERMINAL, never retryable (exactly-once).
            # Re-dispatching could double-execute the side-effecting script.
            if exit_code != 0:
                if watchdog.budget_killed:
                    # The command died BECAUSE the platform-side resource-cap
                    # killer killed the sandbox — never misclassify the kill
                    # as a generic script.failed.
                    raise ScriptBudgetKilledError(_script_budget_killed_message(node_id)) from None
                raise ScriptFailedError(f"Script-mode sandbox exited with code {exit_code} (post-claim, terminal)")
            # FAR-296 script mode: the raw parsed output IS the node output.
            # No LLM envelope extraction (summary/changed_files/pr_url/
            # status/outcome elevation) — output_json carries the script's
            # output verbatim and the summary is a short auto-generated line.
            result_summary = f"script mode: exit_code={exit_code}"
        elif isinstance(output_json, dict):
            result_summary = output_json.get("summary", "")
            changed_files = output_json.get("changed_files", [])
            pr_url = output_json.get("pr_url", "")
            sandbox_session_lost = _is_sandbox_session_lost_echo(output_json)
            _raw_status = output_json.get("status")
            _raw_outcome = output_json.get("outcome")
            if isinstance(_raw_status, str) and not sandbox_session_lost:
                agent_status = _raw_status
            if isinstance(_raw_outcome, str) and not sandbox_session_lost:
                agent_outcome = _raw_outcome
            if sandbox_session_lost:
                # A dead session is never a completed node, regardless of the
                # command's exit code (the wrapper may exit 0 after echoing).
                status = "failed"

        if status == "failed" and not result_summary:
            # Never report a silent empty-summary failure — explain WHY the
            # command produced no usable output.
            result_summary = command_error or "Sandbox agent command failed"

        _cost_estimate_usd = _compute_sandbox_cost(elapsed, output_json)
    finally:
        _state.pr_url = pr_url
        _state.cost_estimate_usd = _cost_estimate_usd
    return _SandboxInterpretation(
        status=status,
        result_summary=result_summary,
        changed_files=changed_files,
        agent_status=agent_status,
        agent_outcome=agent_outcome,
        sandbox_session_lost=sandbox_session_lost,
    )


@dataclass(frozen=True)
class _SandboxInterpretRequest:
    """The phase N-T inputs ``_sandbox_interpret_result`` consumes.

    Grouped into one immutable request so the phase shell takes the shared
    ``_state`` plus this bundle instead of a long keyword-only parameter list
    (Sonar S107). Field names and order mirror the former parameters exactly
    and the call site builds it from the same locals, so every value passed is
    unchanged.
    """

    cmd_result: Any
    watchdog: Any
    node_id: str
    run_id: str
    org_id: str
    session_factory: Callable[..., Any] | None
    sandbox_mode: str
    sandbox_timeout: int
    delivery_sentinel: str | None
    output_schema_json: dict[str, Any] | None
    schema_id: str
    schema_version: int
    schema_validator_mode: str
    start_time: float
    stdout_cap: int
    drained_chunks: list[str]
    _resolved_provider: str


async def _sandbox_interpret_result(
    _state: _SandboxDispatchState,
    request: _SandboxInterpretRequest,
) -> _SandboxInterpretation:
    """Phases N-T: exit code, stream capture/redaction/truncation, the
    stall/no-output terminal paths, ``output.json`` parsing, OTel span
    attributes, output-schema validation and status/summary/cost derivation.

    Extracted verbatim in the FAR-310 hardening wave 2 and decomposed into cohesive
    sub-phases in the FAR-310 hardening wave 3. Every terminal raise keeps its exact
    type, message and ordering so the executor's failure classification is
    unchanged.

    Each sub-phase binds from ``_state`` and publishes back in its own
    ``finally``, so a raise part-way through leaves ``_state`` holding exactly
    what the former in-body locals held. The sub-phases own disjoint field
    sets, so none can clobber another's partial progress:
    ``_sandbox_capture_output_streams`` owns the stream/exit-code fields,
    ``_sandbox_read_output_json`` owns ``output_json``,
    ``_sandbox_validate_output_schema`` owns ``elapsed``/``cost_estimate_usd``
    on its failure path and ``_sandbox_derive_status`` owns
    ``pr_url``/``cost_estimate_usd``. ``streaming_writer_instance`` is no longer
    re-published: phase N only calls ``cleanup()`` and never reassigns it, so
    the former write-back was a no-op.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged.
    """
    cmd_result = request.cmd_result
    watchdog = request.watchdog
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    session_factory = request.session_factory
    sandbox_mode = request.sandbox_mode
    sandbox_timeout = request.sandbox_timeout
    delivery_sentinel = request.delivery_sentinel
    output_schema_json = request.output_schema_json
    schema_id = request.schema_id
    schema_version = request.schema_version
    schema_validator_mode = request.schema_validator_mode
    start_time = request.start_time
    stdout_cap = request.stdout_cap
    drained_chunks = request.drained_chunks
    _resolved_provider = request._resolved_provider
    _sandbox_capture_output_streams(
        _state,
        node_id=node_id,
        run_id=run_id,
        cmd_result=cmd_result,
        start_time=start_time,
        drained_chunks=drained_chunks,
        stdout_cap=stdout_cap,
    )
    await _raise_on_runner_wrapper_error(_state, provider_type=_resolved_provider)
    command_error = await _sandbox_derive_command_error(
        _state,
        cmd_result=cmd_result,
        watchdog=watchdog,
        node_id=node_id,
        run_id=run_id,
        org_id=org_id,
        session_factory=session_factory,
        sandbox_mode=sandbox_mode,
        sandbox_timeout=sandbox_timeout,
        delivery_sentinel=delivery_sentinel,
        stdout_cap=stdout_cap,
        _resolved_provider=_resolved_provider,
    )
    raw_output, output_read_error = await _sandbox_read_output_json(
        _state,
        cmd_result=cmd_result,
        node_id=node_id,
        command_error=command_error,
        sandbox_timeout=sandbox_timeout,
        start_time=start_time,
        _resolved_provider=_resolved_provider,
    )
    output_json: Any = _state.output_json
    await _sandbox_reject_unusable_output(
        _state,
        raw_output=raw_output,
        output_read_error=output_read_error,
        watchdog=watchdog,
        node_id=node_id,
        run_id=run_id,
        org_id=org_id,
        session_factory=session_factory,
        sandbox_mode=sandbox_mode,
        delivery_sentinel=delivery_sentinel,
        stdout_cap=stdout_cap,
        _resolved_provider=_resolved_provider,
        sandbox_timeout=sandbox_timeout,
    )

    _sandbox_emit_output_span(
        _state,
        node_id=node_id,
        run_id=run_id,
        cmd_result=cmd_result,
        watchdog=watchdog,
        sandbox_mode=sandbox_mode,
        start_time=start_time,
    )

    await _sandbox_validate_output_schema(
        _state,
        _SandboxSchemaValidationRequest(
            output_json=output_json,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
            sandbox_mode=sandbox_mode,
            output_schema_json=output_schema_json,
            schema_id=schema_id,
            schema_version=schema_version,
            schema_validator_mode=schema_validator_mode,
            start_time=start_time,
            delivery_sentinel=delivery_sentinel,
            stdout_cap=stdout_cap,
            raw_output=raw_output,
            _resolved_provider=_resolved_provider,
        ),
    )
    return await _sandbox_derive_status(
        _state,
        output_json=output_json,
        command_error=command_error,
        watchdog=watchdog,
        sandbox_mode=sandbox_mode,
        node_id=node_id,
    )


def _sandbox_emit_output_span(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    cmd_result: Any,
    watchdog: Any,
    sandbox_mode: str,
    start_time: float,
) -> None:
    """Phases R/pre-S span events: ``script.finalized`` and ``sandbox.agent.output``.

    Extracted from ``_sandbox_interpret_result`` in the FAR-310 hardening wave 3.
    Reads the stream fields phase N published on ``_state``. Purely
    observational: emits nothing when no span is recording and mutates no
    dispatch state.
    """
    from opentelemetry import trace as _otel_trace

    exit_code: int = _state.exit_code
    agent_stdout: str = _state.agent_stdout
    agent_stderr: str = _state.agent_stderr
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    attempt_key: str | None = _state.attempt_key

    if sandbox_mode == "script":
        _emit_script_span_event(
            "script.finalized",
            {
                "run_id": run_id,
                "node_id": node_id,
                "elapsed_seconds": round(time.monotonic() - start_time, 1),
                "budget_killed": watchdog.budget_killed,
                "exit_code": exit_code if cmd_result is not None else None,
            },
        )

    _span = _otel_trace.get_current_span()
    if _span.is_recording():
        _span.add_event(
            "sandbox.agent.output",
            {
                "stdout": agent_stdout[:_MAX_OTEL_LOG_ATTR],
                "stderr": agent_stderr[:_MAX_OTEL_LOG_ATTR],
                "stdout_length": _stdout_len,
                "stderr_length": _stderr_len,
                "attempt_key": attempt_key or "",
            },
        )


def _escalation_exemption_evidence(exemption: Any) -> Any:
    """Envelope evidence for a granted escalation exemption, else the _UNSET sentinel."""
    if exemption is None:
        return _UNSET
    return exemption.evidence()


async def _sandbox_finalise_envelope(  # NOSONAR S3776 - one terminal-envelope assembly step; the sentinel/artifact/envelope writes are a single documented success-path contract
    _state: _SandboxDispatchState,
    _interpreted: _SandboxInterpretation,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    session_factory: Callable[..., Any] | None,
    sandbox_mode: str,
    delivery_sentinel: str | None,
    stdout_cap: int,
    _resolved_provider: str,
) -> dict[str, Any]:
    """Phase U: delivery-sentinel marker retention, artifact persistence and
    the terminal node envelope.

    Extracted verbatim in the FAR-310 hardening wave 2. This is the dispatch's only
    success-path ``return``.
    """
    status = _interpreted.status
    result_summary = _interpreted.result_summary
    changed_files = _interpreted.changed_files
    agent_status = _interpreted.agent_status
    agent_outcome = _interpreted.agent_outcome
    sandbox_session_lost = _interpreted.sandbox_session_lost
    attempt_key: str | None = _state.attempt_key
    agent_stdout_raw: str = _state.agent_stdout_raw
    agent_stderr_raw: str = _state.agent_stderr_raw
    agent_stdout: str = _state.agent_stdout
    agent_stderr: str = _state.agent_stderr
    output_json: Any = _state.output_json
    pr_url: str = _state.pr_url
    exit_code: int = _state.exit_code
    elapsed: float = _state.elapsed
    _cost_estimate_usd: float = _state.cost_estimate_usd
    _stdout_len: int = _state.stdout_len
    _stderr_len: int = _state.stderr_len
    stdout_truncated: bool = _state.stdout_truncated
    _drift_results: list[Any] = _state.drift_results
    stall_reason: str | None = _state.stall_reason
    _artifact_writer = _state.artifact_writer
    _streaming_writer_instance = _state.streaming_writer_instance
    _stdout_cap = stdout_cap
    # FAR-228 success-path marker: when opt-in AND the sentinel is a
    # FULL-LINE match in the FULL pre-truncation stdout (``agent_stdout_raw``,
    # NOT the head-truncated ``agent_stdout``), persist a delivery_done
    # marker into the marker-row store — the ONLY store guard A /
    # guard B / classification / gate_fired read. The envelope stamp
    # alone was unobservable (nothing reads delivery_done from
    # the outputs dicts); the marker is the durable record that closes the
    # completed-node-then-process-death gap. Best-effort and fail-open:
    # a persist failure must never break a successful run.
    if delivery_sentinel and _source_contains_delivery_sentinel(agent_stdout_raw, delivery_sentinel):
        try:
            await _retain_raw_output_marker(
                session_factory,
                _RawOutputMarkerRequest(
                    run_id=run_id,
                    org_id_raw=org_id,
                    node_id=node_id,
                    attempt_key=attempt_key,
                    summary="Sandbox agent completed with delivery sentinel observed (idempotency gate)",
                    source=agent_stdout_raw,
                    parse_error="",
                    exit_code=exit_code,
                    stdout_length=_stdout_len,
                    stderr_length=_stderr_len,
                    delivery_sentinel=delivery_sentinel,
                    status=status,
                    max_artifact_bytes=_stdout_cap,
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception(
                "sandbox_agent.success_delivery_marker_persist_failed",
                extra={"node_id": node_id, "run_id": run_id},
            )

    # FAR-582: finalize artifacts before returning on main success/failure path.
    await _finalize_artifact_writer(
        _artifact_writer,
        session_factory=session_factory,
        run_id=run_id,
        org_id=org_id,
        node_id=node_id,
        attempt_key=attempt_key,
    )

    # FAR-811: over-cap redacted stdout is retained IN FULL in the artifact
    # store with an envelope pointer (`stdout_artifact`) instead of only the
    # truncated head. Best-effort: a store failure keeps today's inline
    # (truncated) behaviour with no pointer key. Redaction happened BEFORE
    # this point (order unchanged) — the stored bytes are the redacted text.
    # FAR-844: prefer the streaming writer's pointer (incrementally captured
    # during drain) over the one-shot _persist_full_stdout_artifact fallback.
    _stdout_artifact: dict[str, Any] | None = None
    if stdout_truncated:
        if _streaming_writer_instance is not None:
            try:
                _ptr = _streaming_writer_instance.finalize()
                if _ptr is not None:
                    # ``truncated`` reflects the streaming writer's ACTUAL
                    # state (honest notice): the writer is uncapped, so it is
                    # normally False — but if a future cap is reintroduced or
                    # the drain fed more than the writer accepted, surface the
                    # truth rather than advertising a complete artifact.
                    _stdout_artifact = {
                        "rel_path": _ptr.get("rel_path"),
                        "size_bytes": _ptr.get("size_bytes"),
                        "sha256": _ptr.get("sha256"),
                        "stream": "stdout",
                        "compression": _ptr.get("compression"),
                        "truncated": _streaming_writer_instance.truncated,
                        "redacted": True,
                    }
            except Exception:
                _log.warning(
                    "sandbox_agent.streaming_writer_finalize_failed",
                    extra={"node_id": node_id, "run_id": run_id},
                )
        if _stdout_artifact is None:
            _stdout_artifact = _persist_full_stdout_artifact(
                org_id=org_id,
                run_id=run_id,
                node_id=node_id,
                attempt_key=attempt_key,
                node_cap=_stdout_cap,
                redacted_stdout=_redact_raw_output(agent_stdout_raw),
            )

    # FAR-879: stderr parity — persist the full redacted stderr transcript
    # to the artifact store when it exceeds the inline retention cap,
    # mirroring the stdout path above. Best-effort: a store failure keeps
    # today's inline (truncated) behaviour with no pointer key.
    _stderr_artifact: dict[str, Any] | None = None
    stderr_truncated = _stderr_len > _stdout_cap
    if stderr_truncated:
        _stderr_artifact = _persist_full_stderr_artifact(
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            attempt_key=attempt_key,
            node_cap=_stdout_cap,
            redacted_stderr=_redact_raw_output(agent_stderr_raw),
        )

    return _build_sandbox_node_envelope(
        node_id=node_id,
        output=_SandboxNodeOutput(
            status=status,
            summary=result_summary,
            changed_files=changed_files,
            pr_url=pr_url,
            exit_code=exit_code,
            wall_clock_time_ms=int(elapsed * 1000),
            cost_estimate_usd=_cost_estimate_usd,
            cost_source=output_json,
            output_json=output_json,
            agent_stdout=agent_stdout,
            agent_stderr=agent_stderr,
            stdout_length=_stdout_len,
            stderr_length=_stderr_len,
            stdout_truncated=stdout_truncated,
            stdout_artifact=_stdout_artifact if _stdout_artifact is not None else _UNSET,
            stderr_artifact=_stderr_artifact if _stderr_artifact is not None else _UNSET,
            attempt_key=attempt_key,
            agent_status=agent_status,
            agent_outcome=agent_outcome,
            stall_reason=stall_reason,
            sandbox_session_lost=sandbox_session_lost,
            workspace_drift=[
                {
                    "dest": d.dest,
                    "expected_sha": d.expected_sha,
                    "final_sha": d.final_sha,
                    "drift_detected": d.drift_detected,
                }
                for d in _drift_results
            ]
            if _drift_results
            else _UNSET,
            workspace_drift_detected=(any(d.drift_detected for d in _drift_results) if _drift_results else _UNSET),
            escalation_exemption=_escalation_exemption_evidence(_state.escalation_exemption),
        ),
        exclude_from_output=frozenset({"changed_files", "pr_url"}),
        provider=_resolved_provider,
        via_provider=True,
        sandbox_mode=sandbox_mode,
    )


def _validate_against_schema(
    data: Any,
    schema: dict[str, Any],
    *,
    mode: str = "lenient",
    schema_id: str = "unknown",
    schema_version: int = 0,
    repair_budget_config: Any = None,
    _repair_invoke_fn: Any | None = None,
    _repair_info: dict[str, int] | None = None,
) -> tuple[str, list[dict[str, Any]], Any]:
    """Validate *data* against *schema* using Draft202012Validator.

    FAR-899: thin mode-switching dispatcher. Repair orchestration lives in
    ``schema_repair.run_repair_loop``; error-summary formatting in
    ``schema_repair.format_error_summary``.

    Returns:
        ``(outcome, errors, effective_data)`` where outcome is a
        SchemaValidationOutcome value, errors is a list of structured error
        dicts, and ``effective_data`` is the REPAIRED payload when strict-mode
        repair succeeds (PASSED_AFTER_REPAIR) and the ORIGINAL *data*
        otherwise — so a caller never emits a schema-invalid payload after a
        successful repair.

    When *_repair_info* is provided (a mutable dict), it is populated with
    ``"repair_attempts"`` and ``"wasted_attempts"`` from the repair loop so
    the caller can thread them into the FAR-902 enforcement record.

    Raises:
        OutputSchemaValidationError: In strict mode when validation fails
            and repair is exhausted or not applicable.
    """
    from farna.core.pipeline_engine.schema_repair import (
        SchemaValidationOutcome,
        format_error_summary,
        get_repair_budget,
        run_repair_loop,
        validate_against_schema,
    )

    # No schema → nothing to validate
    if not isinstance(schema, dict) or not schema:
        return SchemaValidationOutcome.NO_SCHEMA.value, [], data

    # Run validation
    is_valid, errors = validate_against_schema(data, schema)

    if is_valid:
        return SchemaValidationOutcome.NATIVE_DECODED_AND_VALIDATED.value, [], data

    # Validation failed — handle based on mode
    if mode == "lenient":
        # Graduated validation — FAR-899 reviewer fix, option B:
        # Split enforcement by constraint provenance:
        #   - "required" (the pre-existing enforcement that existed before
        #     FAR-899) MUST STILL RAISE the same retryable error as before.
        #     This preserves the pre-existing contract exactly: pipelines that
        #     used to fail on a bad schema still fail on missing required fields.
        #   - All other constraints (type, enum, const, pattern, format,
        #     bounds, anyOf/oneOf, etc.) are NEWLY-ADDED strictness; under
        #     lenient they are WARN-only so operators can stage the new
        #     strictness without breaking existing pipelines.
        required_errors = [e for e in errors if e.get("constraint") == "required"]
        if required_errors:
            # Pre-existing enforcement: required-field violations raise even
            # in lenient mode, preserving the pre-FAR-899 contract exactly.
            raise OutputSchemaValidationError(
                f"Schema validation failed (required fields missing): (schema={schema_id} v{schema_version}): {format_error_summary(required_errors)}",
                # FAR-902 (D3): a required-field violation is a hard failure
                # even under lenient mode; record it as a post-hoc validation
                # failure so the terminal arm is observable (severity 1).
                outcome=SchemaValidationOutcome.POSTHOC_VALIDATION_FAILED.value,
                validation_errors=required_errors,
            )
        # New-constraint violations (non-required) are warn-only under lenient.
        _log.warning(
            "schema_validation.lenient_bypass",
            extra={
                "schema_id": schema_id,
                "error_count": len(errors),
                "first_error": errors[0] if errors else None,
            },
        )
        return SchemaValidationOutcome.LENIENT_VALIDATION_BYPASSED.value, errors, data

    # Strict mode: delegate repair orchestration to schema_repair.run_repair_loop
    budget = get_repair_budget(repair_budget_config)
    outcome_val, final_errors, effective_data = run_repair_loop(
        data,
        schema,
        budget=budget,
        schema_id=schema_id,
        schema_version=schema_version,
        repair_invoke_fn=_repair_invoke_fn,
        _repair_info=_repair_info,
    )

    # Terminal failure → raise
    if outcome_val in (
        SchemaValidationOutcome.REPAIR_EXHAUSTED.value,
        SchemaValidationOutcome.NATIVE_DECODE_NOT_JSON.value,
        SchemaValidationOutcome.NATIVE_DECODE_FAILED.value,
    ):
        raise OutputSchemaValidationError(
            f"Strict schema validation failed ({outcome_val}): (schema={schema_id} v{schema_version}): {format_error_summary(final_errors)}",
            # FAR-902 (D3): carry the terminal outcome + errors so the caller
            # persists the enforcement record before terminalizing the node.
            outcome=outcome_val,
            validation_errors=final_errors,
        )

    # PASSED_AFTER_REPAIR or other success
    return outcome_val, final_errors, effective_data
