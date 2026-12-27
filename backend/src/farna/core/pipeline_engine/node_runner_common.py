"""Low-level shared internals extracted from :mod:`node_runner` (FAR-3163).

These primitives have no dependency on ``node_runner`` itself, so the
provider-seam adapters and future decomposition clusters can import them
without creating a ``node_runner`` <-> new-module cycle. ``node_runner``
re-exports every name here, so its 160+ intra-module references and every test
monkeypatch string target (``...node_runner._parse_uuid_opt``, etc.) keep
resolving unchanged.

This module MUST NOT import from :mod:`node_runner` — that would reintroduce the
exact cycle this extraction exists to remove. Its only first-party dependencies
are :mod:`farna.core.air_gap` and :mod:`farna.core.secret_patterns` (a re-export
shim over the dependency-free :mod:`farna.credential_redaction` leaf), so it
stays genuinely low-level.
"""

import logging
import re as _re
import uuid
from contextvars import ContextVar
from typing import Any

from farna.core import air_gap
from farna.core.secret_patterns import AWS_ACCESS_KEY_PATTERN, GITHUB_PAT_PATTERN

# Logger identity is preserved EXACTLY. ``node_runner`` used
# ``logging.getLogger(__name__)`` from the ``farna.core.pipeline_engine.node_runner``
# module, so its logger name is that dotted path. The name is hardcoded here
# (not ``__name__``, which would be ``...node_runner_common``) so every caplog
# filter and logger-name assertion that targets the original name keeps working
# after the move.
_log = logging.getLogger("farna.core.pipeline_engine.node_runner")

# FAR-97 pipe-buffer fix: the agent command's stdout/stderr are redirected to a
# log file inside the sandbox so the process can never block on a full stdout
# pipe (a long session emitting >64KB before completion would otherwise stall on
# write). A periodic drain probe reads that file: GROWTH of the file feeds the
# idle watchdog's output-liveness channel (the `output`/`heartbeat` channels),
# while the probe's mere SUCCESS — a sandbox-CONNECTION signal, not agent
# output — feeds only the separate `connection` channel (FAR-1088), so a
# healthy connection can never mask output silence again. On a host-backed
# workspace the provider resolves `/home/user/...` into the private per-run
# control directory, never into the selected host folder.
_SANDBOX_LOG_PATH = "/home/user/agent.log"

# Cap for the stored artifact stdout/stderr blobs. 512KB keeps storage bounded
# while capturing realistic sessions (real runs stream 364KB+; the old 100KB
# cap made every long run look cut mid-JSON). Consumers can tell stored
# truncation from a genuine cut via the stdout_length/stderr_length fields.
_MAX_ARTIFACT_LOG = 512000

# FAR-188 (QA round 1): the raw-output retention DB write is bounded to fit
# inside the node decorator's grace budget (_DECORATOR_GRACE = 5.0s) so a hung
# DB fails open with a log BEFORE the safety-net timer can convert the
# retryable SandboxNodeFailedError into a terminal node_timeout.
_RAW_OUTPUT_MARKER_PERSIST_TIMEOUT = 5.0
# FAR-228: bounded fenced SELECT for the idempotency gate's guard-A marker read
# (3s — fail-open to provision normally on a hung DB, never block dispatch).
_IDEMPOTENCY_GATE_READ_TIMEOUT = 3.0

# Credential redaction for retained raw output (QA round 2): sandbox
# commands run with GITHUB_TOKEN (a PAT) and a per-run egress broker token
# injected (provider credentials stay host-side on the broker), and agent
# ``git push``/``git clone``/``gh`` output routinely embeds tokenized URLs
# like ``https://x-access-token:<PAT>@github.com/...``. The stored
# ``raw_output`` field is scrubbed BEFORE persistence so credentials never
# enter it unmasked. ``_TOKENIZED_GIT_URL_PATTERN`` strips the userinfo from
# any ``http(s)://...@host`` URL; ``_TOKEN_VALUE_PATTERN`` defensively masks
# bare token values that follow known credential labels.
_TOKENIZED_GIT_URL_PATTERN = _re.compile(r"(https?://)[^@\s/]+@")
# Label-based masking (covers short tokens including github_pat_ <50 chars)
# plus the canonical bare-value patterns for fine-grained GitHub PATs and AWS
# access keys, shared from the sensitive_mask canonical list.
_TOKEN_VALUE_PATTERN = _re.compile(
    r"(x-access-token:|gh[pous]_|github_pat_|Bearer\s+|token=)[^\s\"'<>]+"
    r"|" + GITHUB_PAT_PATTERN.pattern + r"|" + AWS_ACCESS_KEY_PATTERN.pattern
)


def _redact_raw_output(raw_text: str) -> str:
    """Best-effort scrub of credentials from retained raw sandbox output.

    FAR-188 (QA round 2): the stored ``raw_output`` marker field must never
    contain live credentials. Both tokenized git URLs (scheme preserved, e.g.
    ``https://x-access-token:<PAT>@github.com/...`` → ``https://<redacted>@github.com/...``)
    and bare token values following known credential labels (``x-access-token:``,
    ``ghp_``/``gho_``/``ghu_``/``ghs_``, ``github_pat_``, ``Bearer ``,
    ``token=``) are masked. NEVER raises: a redaction failure returns the
    original text so retention is never blocked (best-effort, fail open).
    """
    if not isinstance(raw_text, str) or not raw_text:
        return raw_text
    try:
        scrubbed = _TOKENIZED_GIT_URL_PATTERN.sub(r"\1<redacted>@", raw_text)
        return _TOKEN_VALUE_PATTERN.sub(r"\1<redacted>", scrubbed)
    except (_re.error, TypeError, ValueError):
        _log.warning("sandbox_agent.raw_output_redact_failed")
        return raw_text


def _refuse_e2b_probe_when_air_gapped(operation: str, sandbox_ref: str | None, provider_type: str | None) -> None:
    """Refuse an E2B-route sandbox probe while air-gap mode is on (FAR-2977).

    Thin delegate to :func:`farna.core.air_gap.refuse_e2b_probe_when_air_gapped`
    — the ONE shared guard, so this module's post-run probes and
    ``evidence``'s no-op evidence probe enforce the identical policy. Semantics
    (unchanged from the pre-extraction helper):

    * Air-gap OFF -> returns immediately; pre-FAR-2977 behaviour unchanged.
    * A non-E2B route (``kubernetes`` / ``runner_docker``) -> returns
      immediately; only the E2B route contacts the vendor-hosted API.
    * Air-gap ON + the E2B route -> raises
      :class:`AirGapProbeRefusedError` BEFORE the caller builds a provider or
      issues a request.

    The toggle is read at CALL time (never import time), so an admin override
    takes effect on the next probe without a restart.
    """
    air_gap.refuse_e2b_probe_when_air_gapped(operation, sandbox_ref, provider_type)


def _parse_uuid_opt(value: Any) -> uuid.UUID | None:
    """Parse a UUID (or str) to a UUID, or None when absent/unparseable."""
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def _path_matches_any_glob(path: str, globs: list[str]) -> bool:
    """True when *path* matches any of the filesystem-detector globs.

    Supports ``*`` (any run of chars) and ``?`` (single char) via fnmatch,
    matched against the basename, the bare path, and a leading-slash form so
    user globs like ``*.log``, ``/home/user/out/*`` and ``output.json`` all
    behave intuitively.
    """
    import fnmatch

    candidates = (path, path.lstrip("/"))
    base = path.rsplit("/", 1)[-1]
    for glob in globs:
        glob_str = str(glob)
        if fnmatch.fnmatch(path, glob_str) or fnmatch.fnmatch(path.lstrip("/"), glob_str):
            return True
        if fnmatch.fnmatch(base, glob_str):
            return True
        for candidate in candidates:
            if glob_str.endswith("/") and fnmatch.fnmatch(candidate, glob_str + "*"):
                return True
    return False


_conformance_ctx_cv: ContextVar[tuple[Any, ...] | None] = ContextVar("_conformance_ctx", default=None)


def get_conformance_ctx() -> tuple[Any, ...] | None:
    """Return the run-scoped conformance context, or ``None`` when absent.

    The tuple is ``(session_factory, org_id, environment_profile_id,
    pipeline_id, claimed_guardrails, claims_load_failed, run_id)``. ``run_id``
    is the appended seventh slot (FAR-2939); older or partial contexts may
    carry only the first six elements, so every reader indexes defensively.
    """
    return _conformance_ctx_cv.get()


def _runner_binding_env_profile_id() -> uuid.UUID | None:
    """FAR-592 (D6): the run's environment profile id, for the Local refusal.

    Read from the run-scoped conformance context (set by the executor via
    ``set_conformance_ctx``). The tuple is
    ``(session_factory, org_id, environment_profile_id, pipeline_id,
    claimed_guardrails, claims_load_failed, run_id)`` — the THIRD slot (index 2)
    carries ``environment_profile_id``, unpacked positionally below with a
    named local so the slot contract is explicit. ``run_id`` is the appended
    seventh slot (FAR-2939); this helper does not read it. Absent context (unit
    tests, direct dispatch) -> None (no tier refusal applied).
    """
    ctx = get_conformance_ctx()
    if ctx is None or len(ctx) < 3:
        return None
    _session_factory, _org_id, environment_profile_id = ctx[:3]
    return _parse_uuid_opt(environment_profile_id)
