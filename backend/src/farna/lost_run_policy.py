"""Per-pipeline lost-run policy vocabulary and decision helpers.

A pipeline author chooses what happens when a run's executor is lost (worker
shutdown, dead heartbeat, stale-heartbeat sweep): ``fail`` (the default)
terminal-fails the run with the truthful worker-loss code and detail, while
``requeue`` resets/re-dispatches it for re-execution while its ``claim_count``
is within ``lost_run_requeue_limit`` (1..5) and then terminal-fails at the
bound. The claimed-but-nodeless zombie path consults the same policy for
re-dispatch eligibility, but terminal-fails with ``agent.stall`` (legacy
``executor_stalled``) rather than ``harness.worker_lost``. Requeueing
re-executes a run, so it is only safe for idempotent pipelines.

Zero-import leaf module: imported by ``run_admission``, ``cron_helpers``,
``worker_handoff``, ``pipeline_execution``, the API schemas, the MCP tools and
the ``farna-control apply`` models, including modules that must not transit
LangGraph. Both the validation used at every save boundary and the runtime
decision read from THIS module so they can never drift.
"""

from __future__ import annotations

from typing import Any

LOST_RUN_POLICY_FAIL = "fail"
LOST_RUN_POLICY_REQUEUE = "requeue"
LOST_RUN_POLICY_VALUES: tuple[str, ...] = (LOST_RUN_POLICY_FAIL, LOST_RUN_POLICY_REQUEUE)
DEFAULT_LOST_RUN_POLICY = LOST_RUN_POLICY_FAIL
DEFAULT_LOST_RUN_REQUEUE_LIMIT = 1
MIN_LOST_RUN_REQUEUE_LIMIT = 1
MAX_LOST_RUN_REQUEUE_LIMIT = 5

WORKER_LOST_ERROR_CODE = "harness.worker_lost"
RUN_WORKER_LOST_EVENT = "run.worker_lost"
RUN_REQUEUED_EVENT = "run.requeued"
LOST_RUN_HISTORY_EVENT_TYPES: tuple[str, ...] = (RUN_WORKER_LOST_EVENT, RUN_REQUEUED_EVENT)


def normalize_lost_run_policy(value: object) -> str:
    """Validate and return a lost-run policy value, raising ``ValueError`` otherwise."""
    if not isinstance(value, str) or value not in LOST_RUN_POLICY_VALUES:
        allowed = ", ".join(LOST_RUN_POLICY_VALUES)
        raise ValueError(f"lost_run_policy must be one of: {allowed}")
    return value


def normalize_lost_run_requeue_limit(value: object) -> int:
    """Validate and return a requeue limit (1..5), raising ``ValueError`` otherwise."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"lost_run_requeue_limit must be an integer between {MIN_LOST_RUN_REQUEUE_LIMIT} and {MAX_LOST_RUN_REQUEUE_LIMIT}")
    if not MIN_LOST_RUN_REQUEUE_LIMIT <= value <= MAX_LOST_RUN_REQUEUE_LIMIT:
        raise ValueError(f"lost_run_requeue_limit must be between {MIN_LOST_RUN_REQUEUE_LIMIT} and {MAX_LOST_RUN_REQUEUE_LIMIT}")
    return value


def resolve_lost_run_policy(policy: object, limit: object) -> tuple[str, int]:
    """Resolve stored values fail-closed: malformed input never enables a requeue."""
    resolved_policy = policy if isinstance(policy, str) and policy in LOST_RUN_POLICY_VALUES else LOST_RUN_POLICY_FAIL
    resolved_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and MIN_LOST_RUN_REQUEUE_LIMIT <= limit <= MAX_LOST_RUN_REQUEUE_LIMIT else None
    if resolved_policy == LOST_RUN_POLICY_REQUEUE and resolved_limit is None:
        return LOST_RUN_POLICY_FAIL, DEFAULT_LOST_RUN_REQUEUE_LIMIT
    return resolved_policy, resolved_limit if resolved_limit is not None else DEFAULT_LOST_RUN_REQUEUE_LIMIT


def lost_run_should_requeue(policy: object, limit: object, claim_count: object) -> bool:
    """Whether a lost run with *claim_count* claims may be requeued under the policy."""
    resolved_policy, resolved_limit = resolve_lost_run_policy(policy, limit)
    if resolved_policy != LOST_RUN_POLICY_REQUEUE:
        return False
    if isinstance(claim_count, bool) or not isinstance(claim_count, int) or claim_count < 1:
        return False
    return claim_count <= resolved_limit


def describe_lost_worker(dispatcher: object, saq_job_id: object) -> str:
    """Name the lost worker from the run's recorded dispatch identity."""
    parts: list[str] = []
    if isinstance(dispatcher, str) and dispatcher:
        parts.append(f"dispatcher={dispatcher}")
    if isinstance(saq_job_id, str) and saq_job_id:
        parts.append(f"saq_job_id={saq_job_id}")
    return ", ".join(parts) if parts else "worker identity not recorded"


def worker_lost_detail(
    *,
    cause: str,
    dispatcher: object,
    saq_job_id: object,
    policy: object,
    requeue_limit: object,
    claim_count: object,
    requeued: bool,
) -> str:
    """Build the truthful worker-loss detail stamped on a lost run."""
    resolved_policy, resolved_limit = resolve_lost_run_policy(policy, requeue_limit)
    identity = describe_lost_worker(dispatcher, saq_job_id)
    counts = claim_count if isinstance(claim_count, int) and not isinstance(claim_count, bool) else "unknown"
    action = "requeued for re-dispatch" if requeued else "terminal-failed without re-dispatch"
    return f"Worker lost: the worker executing this run was lost ({cause}; {identity}); {action} (lost_run_policy={resolved_policy}, lost_run_requeue_limit={resolved_limit}, claim_count={counts})."


def lost_run_event_payload(
    *,
    run_id: Any,
    pipeline_id: Any,
    policy: object | None,
    requeue_limit: object | None,
    claim_count: object,
    action: str,
    error_code: str | None,
    error_detail: str,
    actor_source: str,
) -> dict[str, Any]:
    """Payload for the ``run.worker_lost`` / ``run.requeued`` audit events."""
    counts = claim_count if isinstance(claim_count, int) and not isinstance(claim_count, bool) else None
    verb = "requeued" if action == "requeued" else "failed"
    payload: dict[str, Any] = {
        "summary": f"Run {verb} after its worker was lost (claim_count={counts})",
        "actor_source": actor_source,
        "pipeline_run_id": str(run_id),
        "pipeline_id": str(pipeline_id) if pipeline_id is not None else None,
        "claim_count": counts,
        "action": action,
        "error_code": error_code,
        "error_detail": error_detail,
    }
    if policy is not None:
        resolved_policy, resolved_limit = resolve_lost_run_policy(policy, requeue_limit)
        payload["lost_run_policy"] = resolved_policy
        payload["lost_run_requeue_limit"] = resolved_limit
        payload["summary"] = f"Run {verb} after its worker was lost (lost_run_policy={resolved_policy}, claim_count={counts})"
    return payload
