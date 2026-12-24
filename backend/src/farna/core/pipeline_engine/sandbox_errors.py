"""Sandbox exception types (FAR-1085).

Lightweight module — no heavy imports (langgraph, e2b, langchain_core).
The API layer and other modules that need to catch these exceptions can
import from here without pulling in the full node_runner dependency tree.
"""

import uuid


class SandboxNodeFailedError(Exception):
    """A sandbox-agent node failed due to sandbox infrastructure (retryable).

    Raised for a stall (idle watchdog), a command timeout, or a non-zero exit
    code with no parseable ``output.json``. The executor maps this to the
    retryable path (fenced reset to ``pending`` + SAQ retry) instead of a
    silent wrong-success completion.

    ``node_id`` is carried so the executor's FAR-228 idempotency gate (guard B)
    can resolve which node failed without re-deriving it from the message.
    Omitting ``node_id`` (e.g. ``SandboxNodeFailedError("msg")`` in tests)
    disables guard B — the transient retry proceeds exactly as before.

    ``error_code`` is the canonical dotted code carried by this exception
    family; subclasses override it and the write boundary maps it through the
    registry so a raw class name never becomes the stored code.
    """

    error_code: str = "sandbox.no_output_json"

    def __init__(self, message: str = "", *, node_id: str | None = None) -> None:
        super().__init__(message)
        self.node_id = node_id


class SandboxCapacityExceededError(SandboxNodeFailedError):
    """Org sandbox capacity reached — dispatch-time gate and resume-path gate, FAR-3302.

    Raised by two seams, both now the ONE class:

    * the dispatch-time capacity gate (``node_inflight``) — raised BEFORE
      sandbox provisioning when the org is at capacity; a PRE-CLAIM, retryable
      failure built from the ``RunnerCapacityDeniedError`` message;
    * the resume gates (``executor._enforce_resume_sandbox_capacity`` and
      ``run_shape._enforce_resume_pipeline_capacity``) — built from the org
      UUID and carrying it as ``org_id``.

    Maps to ``capacity.org`` via the executor's LEGACY_ALIASES (keyed on the
    class name). ``node_id`` from the SandboxNodeFailedError carrier remains
    accepted and defaults to ``None``.
    """

    error_code: str = "capacity.org"

    def __init__(
        self,
        value: uuid.UUID | str,
        *,
        node_id: str | None = None,
    ) -> None:
        if isinstance(value, uuid.UUID):
            self.org_id: uuid.UUID | None = value
            message = f"Sandbox concurrency limit reached for org {value}; gate left undecided. Retry when capacity frees up."
        else:
            self.org_id = None
            message = value
        super().__init__(message, node_id=node_id)


class SandboxTierRefusedError(SandboxNodeFailedError):
    """A provider tier refused this dispatch at provision time (FAR-592 D6).

    Terminal (D7-refusal posture): the tier cannot safely honour the dispatch,
    so it refuses rather than failing open. Raised by two call sites:

    * The Local (host-subprocess) tier, when bindings carry standing provider
      credentials and the profile lacks ``allow_runner_env_bindings`` — the
      Local tier has no container isolation, so it MUST refuse.
    * The Docker / Bundled Runner tier, when the profile requests
      ``network_policy='selected'`` — Docker cannot enforce per-host egress
      allowlists (no ``NET_ADMIN`` in the hardened workspace), so it MUST
      refuse instead of silently granting full outbound (FAR-1064).

    Maps to ``sandbox.tier_refused`` via the executor's LEGACY_ALIASES.
    """

    error_code: str = "sandbox.tier_refused"
