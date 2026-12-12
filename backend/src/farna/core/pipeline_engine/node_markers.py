"""Delivery-sentinel / raw-output-marker / idempotency-gate-read cluster (FAR-3163).

Extracted verbatim from :mod:`node_runner` (slice 4). The functions here build,
persist and read the ``run_node_outputs`` raw-output retention markers (FAR-188),
derive the delivery-done sentinel (FAR-228) and read the fenced marker gate
(guard A).

Dependency direction: this module imports shared internals from
:mod:`node_runner_common` (the logger identity, the credential redactor and the
marker timing/cap constants) and never from :mod:`node_runner` — that would
reintroduce the cycle this extraction exists to remove. ``node_runner``
re-imports and re-exports every name here, so its intra-module references and
the test monkeypatch strings that target ``...node_runner.<name>`` keep
resolving for every call site that lives in ``node_runner`` itself.
"""

import asyncio
import re as _re
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from farna.core.pipeline_engine.idempotency import node_idempotency_key
from farna.core.pipeline_engine.node_runner_common import (
    _IDEMPOTENCY_GATE_READ_TIMEOUT,
    _MAX_ARTIFACT_LOG,
    _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT,
    _log,
    _redact_raw_output,
)
from farna.db.rls import set_rls_execution_context, set_rls_org

# GitHub PR URL in raw sandbox output (FAR-188): the FIRST match becomes the
# marker's canonical ``pr_url``. Case-SENSITIVE on purpose (FAR-1402) — the
# flag-relevant literals (https/github/pull) are always lowercase in gh's own
# echo, while a case-variant agent-prose mention must not win the first match
# and be persisted as THE delivery URL. The FAR-1274 detector sweep in
# ``db.crud.run`` scans agent text instead and deliberately carries
# re.IGNORECASE there. Every copy of this pattern — pattern AND flags — is
# pinned by ``tests/unit/db/test_pr_url_regex_pins.py``.
_PR_URL_PATTERN = _re.compile(r"https?://github\.com/[A-Za-z\d_.-]+/[A-Za-z\d_.-]+/pull/\d+")


def _extract_pr_url(raw_text: str) -> str:
    """Best-effort GitHub PR URL extraction from raw sandbox output.

    FAR-188: when ``output.json`` fails to parse, the run record retains the RAW
    content so a ``pr_url`` the agent created inside the sandbox is never lost.
    Classification (FAR-189) reads the marker directly instead of re-parsing.
    """
    if not raw_text:
        return ""
    match = _PR_URL_PATTERN.search(raw_text)
    return match.group(0) if match else ""


def _normalize_marker_text(raw: Any) -> str:
    """Normalize a raw-output source to text — bytes decoded exactly once."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


# FAR-228: the delivery sentinel must match as a FULL line, never a substring
# (a mid-line occurrence in unrelated log prose must not fabricate a delivery).
# ``^<sentinel>\r?$`` with MULTILINE + re.escape — the sentinel is a literal the
# pipeline author chose, not a pattern. Compiled once at module load.
def _compile_delivery_sentinel_pattern(sentinel: str | None) -> _re.Pattern[str] | None:
    """Compile the full-line sentinel matcher for *sentinel* (or None)."""
    if not sentinel or not isinstance(sentinel, str):
        return None
    try:
        return _re.compile(rf"^{_re.escape(sentinel)}\r?$", _re.MULTILINE)
    except (_re.error, TypeError):
        _log.warning("sandbox_agent.delivery_sentinel_pattern_failed")
        return None


def _source_contains_delivery_sentinel(text: Any, sentinel: str | None) -> bool:
    """True when *text* contains *sentinel* as a FULL LINE (FAR-228).

    Full-line match only — ``re.search(r'^<sentinel>\r?$', text, re.M)``. A
    mid-line occurrence (e.g. the sentinel embedded inside a JSON summary or a
    log line) never counts, so the gate cannot be tripped by incidental prose.
    Never raises on non-str input (coerced via ``_normalize_marker_text``).
    """
    pattern = _compile_delivery_sentinel_pattern(sentinel)
    if pattern is None:
        return False
    return pattern.search(_normalize_marker_text(text)) is not None


def _marker_delivery_done_for_node(markers: Any, run_id: Any, node_id: str) -> bool:
    """True when any raw-output marker for ``(run_id, node_id)`` carries
    ``delivery_done is True`` (FAR-228 — shared by guard A in the node body and
    guard B in the executor).

    The attempt_key is ``run:{run_id}:node:{node_id}:{claim_count}``. Matching
    uses the delimited fragments ``run:{run_id}:`` (the key PREFIX) and
    ``:node:{node_id}:`` (mid-key, trailing ``:``) so ``run-1`` never matches
    ``run-11`` and ``node-a`` never matches ``node-a11`` (delimiter trap).
    Non-dict markers / non-dict ``markers`` are ignored.
    """
    if not isinstance(markers, dict):
        return False
    run_tag = f"run:{run_id}:"
    node_tag = f":node:{node_id}:"
    for marker in markers.values():
        if not isinstance(marker, dict) or marker.get("delivery_done") is not True:
            continue
        key = marker.get("attempt_key")
        if isinstance(key, str) and run_tag in key and node_tag in key:
            return True
    return False


@dataclass(frozen=True)
class _RawOutputMarkerRequest:
    """Everything ``_retain_raw_output_marker`` needs to build + persist a marker.

    Grouped so the retention helper takes a single immutable request rather than
    a long parameter list (Sonar S107); the field set/order mirrors the marker
    builder's inputs and the shared fields the persist leg consumes.
    """

    run_id: str
    org_id_raw: Any
    node_id: str
    attempt_key: str | None
    summary: str
    source: Any
    parse_error: str
    exit_code: int
    stdout_length: int
    stderr_length: int
    delivery_sentinel: str | None = None
    status: str = "failed"
    index: int | str | None = None
    payload: str | bytes | None = None
    max_artifact_bytes: int = _MAX_ARTIFACT_LOG
    stdout_artifact: dict[str, Any] | None = None
    stderr_artifact: dict[str, Any] | None = None


async def _retain_raw_output_marker(
    session_factory: Callable[..., Any] | None,
    request: _RawOutputMarkerRequest,
) -> None:
    """Single builder + persist for a raw-output retention marker (FAR-188).

    Both failure branches (no-parseable output.json and stall/timeout) funnel
    through this ONE helper so the marker shape cannot drift between them.
    *status* defaults to ``"failed"`` (the failure branches); the FAR-228
    success path passes ``"completed"`` so a delivery_done marker written for a
    successful run records its real status, never a misleading failure.

    ``source`` is the FULL pre-truncation evidence: for the no-parseable branch
    it is the union of the file content AND the captured stdout; for the
    stall/timeout branch it is whatever raw source is available (the drained
    tail, which the drain window bounds to the last ``_MAX_DRAIN_WINDOW``
    (512KB) bytes — the retained ``raw_output`` therefore reflects that
    bounded tail, never a multi-MB log). Bytes are decoded exactly once;
    ``pr_url`` is extracted from the FULL UNREDACTED source, then the stored
    ``raw_output`` copy is scrubbed of credentials (``_redact_raw_output``)
    and ONLY THEN truncated to ``max_artifact_bytes`` for storage (the legacy
    512KB ``_MAX_ARTIFACT_LOG``, or the node's FAR-792 full-retention cap when
    the impl passes it).

    FAR-228: when *delivery_sentinel* is non-empty AND the pre-truncation
    ``source`` contains the sentinel as a FULL LINE, ``delivery_done: True`` is
    stamped onto the marker — the run's side-effecting delivery (e.g. an email)
    already happened even though the node is failing/retrying. The persist is
    monotone at the same-key write (see ``_persist_raw_output_marker``): a
    retry marker without the sentinel never unsets an existing
    ``delivery_done``.

    ``index`` / ``payload`` (FAR-438) are threaded through to the persisted
    marker's ``idempotency_key`` derivation so a fan-out cardinality position
    and a content-version payload are folded into the key — the SAME arguments
    the executor's suppression read passes, so both sides compute the identical
    key. The sandbox node body call sites pass ``None`` (a single node has no
    separate fan-out item / content-edit payload here; the node_id already
    encodes ``parent+index`` for fan-out children).
    """
    text = _normalize_marker_text(request.source)
    marker: dict[str, Any] = {
        "_modulo_marker": True,
        "status": request.status,
        "summary": request.summary,
        "raw_output": _redact_raw_output(text)[: request.max_artifact_bytes],
        "parse_error": request.parse_error,
        "pr_url": _extract_pr_url(text),
        "exit_code": request.exit_code,
        "stdout_length": request.stdout_length,
        "stderr_length": request.stderr_length,
        "attempt_key": request.attempt_key,
        "node_id": request.node_id,
    }
    if _source_contains_delivery_sentinel(text, request.delivery_sentinel):
        marker["delivery_done"] = True
    if request.stdout_artifact is not None:
        marker["stdout_artifact"] = request.stdout_artifact
    if request.stderr_artifact is not None:
        marker["stderr_artifact"] = request.stderr_artifact
    await _persist_raw_output_marker(
        session_factory,
        run_id=request.run_id,
        org_id_raw=request.org_id_raw,
        node_id=request.node_id,
        attempt_key=request.attempt_key,
        marker=marker,
        index=request.index,
        payload=request.payload,
    )


async def _persist_raw_output_marker(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    node_id: str,
    attempt_key: str | None,
    marker: dict[str, Any],
    index: int | str | None = None,
    payload: str | bytes | None = None,
    promote_newest_key: bool = False,
    preserve_delivery_done: bool = True,
) -> bool:
    """Best-effort persist of a raw-output retention marker
    (a ``run_node_outputs`` marker ROW keyed by the original attempt_key —
    the store leg since B2c; the legacy runs blob columns it used to share
    the ``runs`` table with are dropped by migration 0215).

    FAR-188 (QA round 1): the marker lives in a DEDICATED store keyed by
    ``attempt_key`` — NEVER inside the outputs/telemetry dicts. This
    keeps the Agent Return Contract clean: the node-output endpoint can
    never serve raw stdout, ``recover_node``'s already-completed guard never
    sees a fake completed node, and finalize's split-output machinery never
    touches the marker.

    Keyed by ``attempt_key`` (not ``node_id``) so a retry that re-executes the
    same node does not clobber the previous attempt's evidence: if an existing
    marker for the SAME attempt_key already carries a non-empty ``pr_url`` it is
    preserved (a retry's empty pr_url never wipes attempt-1's evidence).

    The whole session body is bounded by ``asyncio.wait_for(..., timeout=
    _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT)``: a hung DB fails open with a log
    BEFORE the node decorator grace budget is consumed, so the retryable
    ``SandboxNodeFailedError`` survives instead of being replaced by a terminal
    ``node_timeout``.

    NEVER raises (except cancellation): a persistence failure must not block the
    node's retryable raise — run terminalization depends on it.

    DURABILITY GAP (known, documented, FAR-438): because the persist is
    best-effort and swallows failures (a timeout or an exception is logged via
    ``sandbox_agent.raw_output_marker_persist_timeout_or_error`` and the run
    proceeds), the read-before-write dedupe's evidence (the ``delivery_done``
    sentinel + the stamped ``idempotency_key``) can be LOST on a DB hiccup. If a
    delivery genuinely happened but its marker was not persisted, the next
    transient retry will NOT see ``delivery_done`` and will re-fire — a
    potential double-write. This is a deliberate trade (failing open to preserve
    the retryable raise beats blocking terminalization), but it means the
    idempotency gate is best-effort, not exactly-once, under DB failure.
    """
    if session_factory is None:
        _log.warning(
            "sandbox_agent.raw_output_marker_skip_no_session",
            extra={"run_id": run_id, "node_id": node_id},
        )
        return False
    if not run_id:
        _log.warning("sandbox_agent.raw_output_marker_skip_no_run_id", extra={"node_id": node_id})
        return False
    org_uuid: uuid.UUID | None = None
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        _log.warning(
            "sandbox_agent.raw_output_marker_skip_unparseable_org",
            extra={"run_id": run_id, "node_id": node_id},
        )
        return False

    try:
        await asyncio.wait_for(
            _write_raw_output_marker(
                session_factory,
                org_uuid=org_uuid,
                run_id=run_id,
                node_id=node_id,
                attempt_key=attempt_key,
                marker=marker,
                index=index,
                payload=payload,
                promote_newest_key=promote_newest_key,
                preserve_delivery_done=preserve_delivery_done,
            ),
            timeout=_RAW_OUTPUT_MARKER_PERSIST_TIMEOUT,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "sandbox_agent.raw_output_marker_persist_timeout_or_error",
            extra={"run_id": run_id, "node_id": node_id, "attempt_key": attempt_key},
        )
        return False
    return True


# B2c (FAR-583): a marker-savepoint transaction-aborting failure loses the
# persist for the attempt and is claimed loudly as
# sandbox_agent.raw_output_marker_persist_uncommitted - there is no legacy
# fallback leg any more (B2c readers are new-table-only; the columns died
# with the drop migration 0215).


async def _write_raw_output_marker(
    session_factory: Callable[..., Any],
    *,
    org_uuid: uuid.UUID | None,
    run_id: str,
    node_id: str,
    attempt_key: str | None,
    marker: dict[str, Any],
    index: int | str | None = None,
    payload: str | bytes | None = None,
    promote_newest_key: bool = False,
    preserve_delivery_done: bool = True,
) -> None:
    """Bounded persist of a single raw-output retention marker row.

    Imports live INSIDE the try so a first-call import failure is
    swallowed+logged like any other persist failure — it must never
    propagate and convert the retryable raise into a generic failed node.
    """
    from sqlalchemy import select as _sql_select

    from farna.db.crud.run_node_outputs import (
        read_run_node_outputs_raw,
        write_run_markers,
    )
    from farna.db.models.run import Run as _RunModel

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            # Coerce the string run id to its UUID form for the row lookup:
            # production callers always pass ``str(run.id)``, and a Uuid-typed
            # column cannot bind a raw string on the generic (non-native-uuid)
            # backends. A non-uuid run id (defensive) keeps the raw string.
            run_id_filter: Any = run_id
            with suppress(ValueError):
                run_id_filter = uuid.UUID(run_id)
            # FAR-1601 (verified — this is NOT an unbounded hot-`runs` wait):
            # this row lock is bounded CLIENT-side. Its ONLY call site wraps
            # the whole session body in ``asyncio.wait_for(...,
            # _RAW_OUTPUT_MARKER_PERSIST_TIMEOUT)`` (5 s), so a contended run
            # row can stall this persist for at most 5 s — never silently past
            # the Fly HAProxy 30-minute session window (FAR-1524 O11). A
            # server-side ``SET LOCAL lock_timeout`` was deliberately NOT
            # added: ``mutation_row_lock_timeout_ms`` (5000 ms) EQUALS that
            # client bound and its timer starts later (after pool checkout and
            # the two RLS ``set_config`` calls above), so it could never fire
            # first — decorative dead code. On expiry the caller logs
            # ``sandbox_agent.raw_output_marker_persist_timeout_or_error`` and
            # the best-effort persist fails open (the documented FAR-438
            # durability gap), which is the recovery this path already
            # accepts.
            run = (await session.execute(_sql_select(_RunModel).where(_RunModel.id == run_id_filter).with_for_update())).scalar_one_or_none()
            if run is None:
                _log.warning(
                    "sandbox_agent.raw_output_marker_skip_row_not_found",
                    extra={
                        "run_id": run_id,
                        "node_id": node_id,
                        "hint": "row missing or RLS-hidden by another org",
                    },
                )
                return
            # B2c (FAR-583): the writers no longer touch the runs blob
            # columns (dropped by migration 0215) - the markers
            # merge reads the CURRENT new-table state
            # (the run row is still locked FOR UPDATE, so the read-merge-write
            # serialises exactly like the former ORM leg). One reassembly
            # call, then the REPLACE write below.
            markers = dict((await read_run_node_outputs_raw(session, run_id=run.id, organisation_id=org_uuid)).markers or {})
            key = attempt_key or f"run:{run_id}:node:{node_id}:fallback"
            # FAR-438 read-before-write: stamp the derived per-node idempotency key
            # (from the run's PERSISTED run-level key) so a re-run that reuses the
            # same key can suppress a duplicate write. Fail-open — a missing or
            # malformed persisted key simply stamps nothing. Monotone: setdefault
            # never downgrades an already-applied marker's key. ``index`` and
            # ``payload`` are threaded into the derivation so fan-out cardinality
            # and content-version keys are computed consistently with the
            # suppression read (executor ``_idempotency_gate_ok``) — the same
            # node_id at a different `index`, or the same node_id with an edited
            # `payload`, must derive a DIFFERENT key.
            run_ref = run.idempotency_key if hasattr(run, "idempotency_key") else None
            _stamp_marker_idempotency_key(
                marker,
                run_ref,
                node_id=node_id,
                index=index,
                payload=payload,
                promote_newest_key=promote_newest_key,
            )
            persisted_marker = _merge_existing_raw_output_marker(
                marker,
                markers.get(key),
                promote_newest_key=promote_newest_key,
                preserve_delivery_done=preserve_delivery_done,
            )
            markers[key] = persisted_marker
            if org_uuid is None:
                # qa rider e: an explicit guard instead of `assert` - asserts
                # vanish under -O and the failure mode would be an opaque
                # None-org write into the repo gate.
                raise RuntimeError("raw-output marker persist requires a parsed organisation id for the run_node_outputs leg")
            # FAR-583: post-merge marker REPLACE into run_node_outputs. The
            # MERGED dict is stored (prior pr_url preserved, delivery_done
            # monotone) - one row per attempt key, delete-absent. B2c: there
            # is no legacy copy any more, so a savepoint-scoped failure loses
            # the persist for this attempt and is claimed loudly (the next
            # marker persist re-merges from the durable rows).
            try:
                async with session.begin_nested():
                    await write_run_markers(
                        session,
                        run_id=run.id,
                        organisation_id=org_uuid,
                        markers=markers,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_marker_uncommitted_failure(exc, run_id=run_id, node_id=node_id, key=key)
            _log.info(
                "sandbox_agent.raw_output_marker_persisted",
                extra={
                    "run_id": run_id,
                    "node_id": node_id,
                    "attempt_key": key,
                    "retained_bytes": len(persisted_marker.get("raw_output") or ""),
                },
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "sandbox_agent.raw_output_marker_persist_failed",
            extra={"run_id": run_id, "node_id": node_id, "attempt_key": attempt_key},
        )


def _stamp_marker_idempotency_key(
    marker: dict[str, Any],
    run_ref: str | None,
    *,
    node_id: str,
    index: int | str | None,
    payload: str | bytes | None,
    promote_newest_key: bool,
) -> None:
    """Stamp the derived per-node idempotency key onto *marker* (FAR-438).

    Fail-open: a missing persisted ``run_ref`` stamps nothing, and a malformed
    ref is swallowed. Monotone: ``setdefault`` never downgrades an applied key.
    The CONNECTOR path (``promote_newest_key``) promotes the newest derived
    key so a content-edit re-run's latest delivery is independently
    suppressible while a superseded content-version is not (FAR-458).
    """
    if not run_ref:
        return
    with suppress(TypeError, ValueError):
        derived = node_idempotency_key(run_ref, node_id, index=index, payload=payload)
        if promote_newest_key:
            marker["idempotency_key"] = derived
        else:
            marker.setdefault("idempotency_key", derived)


def _log_marker_uncommitted_failure(exc: Exception, *, run_id: str, node_id: str, key: str) -> None:
    """Loud claim when the savepoint-scoped marker write loses the persist.

    ``sqlstate_of`` walks ``__context__``, so the savepoint's 25P02
    rollback-wrapper failure does NOT mask the ORIGINAL transaction-aborting
    state (40P01 etc.). A transaction-aborting failure poisons the whole
    transaction; the outer handler still swallows (persist never-raise).
    """
    from sqlalchemy.exc import SQLAlchemyError

    from farna.db.sqlstates import sqlstate_of

    sqlstate = sqlstate_of(exc) if isinstance(exc, SQLAlchemyError) else None
    _log.exception(
        "sandbox_agent.raw_output_marker_persist_uncommitted run=%s node_id=%s attempt_key=%s sqlstate=%s",
        run_id,
        node_id,
        key,
        sqlstate,
    )


def _merge_existing_raw_output_marker(marker: dict[str, Any], existing: Any, *, promote_newest_key: bool = False, preserve_delivery_done: bool = True) -> dict[str, Any]:
    """Monotone preservation: a prior attempt's evidence is never wiped by a retry.

    A prior marker's non-empty ``pr_url`` and an OR'd ``delivery_done`` are
    retained; all other marker fields come from the new ``marker`` unchanged
    (pr_url is preserved as-is so a retry's empty pr_url never wipes
    attempt-1's evidence).

    ``promote_newest_key`` (FAR-458 connector path) inverts the
    ``idempotency_key`` handling: instead of pinning the marker to the first /
    existing derived key, the NEWEST delivered content-version's key wins. This
    is what lets a content-edit re-run promote a fresh key (so the edited
    delivery is independently suppressible) rather than being pinned to a
    superseded content-version's key (which would re-fire the edited payload as
    an un-deduped double-submit).

    ``preserve_delivery_done`` (FAR-531) — ``False`` for the connector INTENT
    and definite-NO-DELIVERY writes: those markers describe a write that has
    NOT (yet) been confirmed delivered, so inherited delivery evidence from a
    SUPERSEDED key's marker must not bleed in. Without this, an intent marker
    written for a NEW content-version (different derived key, same slot) would
    merge with the previous key's ``delivery_done: True`` row and claim the NEW
    key was already delivered BEFORE the write fired — a fail_closed-relevant
    silent miss (the new write's crash would look like a confirmed delivery and
    suppress its legitimate re-fire). The delivery stamp itself keeps the OR
    (it only fires after a genuine delivery, where the new marker already
    carries ``delivery_done: True`` itself).

    QA Fix 2 (FAR-531): the drop is keyed on IDENTITY — delivery evidence is
    dropped ONLY when the incoming marker carries a DIFFERENT derived key than
    the existing marker (the superseded content-version case above). When the
    keys MATCH, ``delivery_done`` is still OR'd even under
    ``preserve_delivery_done=False``: a same-key intent / no-delivery persist
    arriving AFTER a confirmed delivery stamp (concurrent-attempt window, or a
    brownout re-run whose gate read timed out but whose persist succeeded) must
    not WIPE the delivered evidence — wiping it let a later attempt re-fire a
    write that had already delivered (a duplicate). Delivered evidence for the
    same key is monotone: the gate suppresses on ``delivery_done`` + matching
    key regardless of which kind of marker shares the slot.
    """
    if not isinstance(existing, dict):
        return marker
    preserved: dict[str, Any] = {}
    if existing.get("pr_url"):
        preserved["pr_url"] = existing["pr_url"]
    marker_key = marker.get("idempotency_key")
    same_derived_key = marker_key is not None and existing.get("idempotency_key") == marker_key
    if (preserve_delivery_done or same_derived_key) and (existing.get("delivery_done") or marker.get("delivery_done")):
        preserved["delivery_done"] = True
    if promote_newest_key:
        if marker.get("idempotency_key"):
            preserved["idempotency_key"] = marker["idempotency_key"]
    elif existing.get("idempotency_key"):
        preserved["idempotency_key"] = existing["idempotency_key"]
    merged = dict(marker)
    merged.update(preserved)
    return merged


def _idempotency_gate_skipped_envelope(node_id: str, *, gate_tag: str = "email_sent", delivered: bool = True) -> dict[str, Any]:
    """FAR-228: the single artifact envelope produced by BOTH guards.

    The ``output_json`` sub-key is REQUIRED so ``_split_sandbox_agent`` returns
    a proper dict into ``outputs_json[node_id]`` (not None); the skip marker
    makes ``_node_output_has_valid_artifact`` count it, so ``work_intact``
    computes True for the single-node gated run; and ``idempotency_gate`` is
    what suppresses agent_signal re-firing (NEVER ``status == "skipped"`` —
    template-error skips fire today).

    ``gate_tag`` (FAR-458) is the driver-readable reason recorded under
    ``idempotency_gate`` — the sandbox path defaults to ``"email_sent"`` (the
    FAR-228 delivery sentinel); a connector node that suppressed a duplicate
    write passes ``"connector_write_suppressed"`` so observability shows the
    real cause rather than a misleading email tag. Any non-empty tag works:
    ``_node_output_has_idempotency_gate`` only checks truthiness.

    ``delivered`` (FAR-531 AC4 — envelope honesty): ``True`` only when the
    suppression reason is a CONFIRMED prior delivery (the sandbox sentinel and
    the ``connector_write_suppressed`` dedup tag). The fail-closed AMBIGUOUS
    suppression (``"connector_write_fail_closed"``) suppressed a write whose
    delivery is UNKNOWN — claiming ``delivery_done: True`` there would
    misreport a suppressed-never-fired write as delivered, so it passes
    ``delivered=False``. Suppressed ≠ delivered.
    """
    return {
        "artifacts": [
            {
                "node_id": node_id,
                "status": "skipped",
                "output": {
                    "output_json": {
                        "status": "skipped",
                        "delivery_done": delivered,
                        "idempotency_gate": gate_tag,
                    }
                },
            }
        ]
    }


async def _read_run_raw_output_markers_for_gate(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: str,
    org_id_raw: Any,
    claim_lease: str | None,
    node_id: str,
) -> dict[str, Any] | None:
    """FAR-228 guard A: SINGLE fenced read of the run's raw-output markers.

    Bounded by ``_IDEMPOTENCY_GATE_READ_TIMEOUT`` (3s); fail-open to ``None``
    (provision normally) on any failure — the gate must never block dispatch.
    Fenced on the claim token + ``status='running'`` exactly like the dispatch
    marker (``_acquire_dispatch_marker``) so a superseded executor never reads
    a successor's markers as its own. This is a SEPARATE read from the atomic
    dispatch marker (A4) — do NOT fuse them.

    FAR-583: the decision logic (the dict-or-None contract below) is
    byte-for-byte unchanged — only the STORAGE SOURCE + STATEMENT SHAPE moved
    (qa M4/M5): the old predicate SELECT + fat all-sides fallback reader (two
    statements, a TOCTOU window vs terminalize, and every blob side fetched on
    the per-node hot path) is replaced by the repo's SINGLE fenced
    markers-scoped reader :func:`modulo.db.crud.run_node_outputs.read_run_markers_fenced`
    — the fence predicates (id + org + claim_token + ``status='running'``)
    moved INTO that one statement, which reassembles the markers
    (new-table-only since B2c - the legacy fallback leg is removed) and
    serves ``None`` on a fence miss
    (byte-for-byte the same visibility the fenced single-column gate read
    had). LOCK-FREE exactly as before (no FOR UPDATE on this read).
    """
    if session_factory is None or not claim_lease:
        return None
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return None
    from farna.db.crud.run_node_outputs import read_run_markers_fenced
    from farna.db.rls import set_rls_execution_context, set_rls_org

    async def _read() -> dict[str, Any] | None:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            # Storage re-point (FAR-583 qa M4/M5): ONE fenced statement — the
            # run-row predicate SELECT above is gone; the fence lives inside
            # the repo reader.
            return await read_run_markers_fenced(
                session,
                run_id=uuid.UUID(run_id),
                organisation_id=org_uuid,
                claim_token=claim_lease,
                for_update=False,
            )

    try:
        return await asyncio.wait_for(_read(), timeout=_IDEMPOTENCY_GATE_READ_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "sandbox_agent.idempotency_gate_read_failed",
            extra={"node_id": node_id, "run_id": run_id},
            exc_info=True,
        )
        return None
