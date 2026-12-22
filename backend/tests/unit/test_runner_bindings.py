"""FAR-592 (D6): per-agent Model Backend env-var runner-bindings — unit tests."""

from __future__ import annotations

import uuid

import pytest

from farna.core.pipeline_engine.node_runner import _build_sandbox_envs
from farna.core.runner_bindings import (
    RESERVED_ENV_VAR_PREFIXES,
    RESERVED_ENV_VARS,
    is_reserved_env_var,
)
from farna.db.runner_binding_constraints import (
    BindingValidationError,
    known_source_fields_for,
    validate_binding_pair,
    validate_target_env_var,
)


class TestReservedEnvVarConstant:
    """The reserved list is a NAMED, TESTED constant (denylist limitation documented in docs)."""

    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("FARNA_CONTROL_API_KEY", id="modulo_minted_runner_key"),
            pytest.param("GITHUB_TOKEN", id="github_pat_node_wins_override"),
            pytest.param("LD_PRELOAD", id="loader_injective"),
            pytest.param("LD_LIBRARY_PATH", id="loader_library_path"),
            pytest.param("PATH", id="path"),
            pytest.param("NODE_OPTIONS", id="node_options"),
            pytest.param("PYTHONPATH", id="pythonpath"),
            pytest.param("PYTHONSTARTUP", id="pythonstartup"),
            pytest.param("BASH_ENV", id="bash_env"),
            pytest.param("ENV", id="env"),
            pytest.param("DOCKER_HOST", id="docker_host_redirection"),
        ],
    )
    def test_named_reserved_var_is_denied(self, name: str) -> None:
        assert name in RESERVED_ENV_VARS
        assert is_reserved_env_var(name)

    def test_git_proxy_config_family_denied_by_prefix(self) -> None:
        assert "GIT_PROXY_COMMAND" not in RESERVED_ENV_VARS  # family matches via prefix
        assert is_reserved_env_var("GIT_PROXY_COMMAND")
        assert is_reserved_env_var("GIT_CONFIG_GLOBAL")
        assert is_reserved_env_var("GIT_SSL_NO_VERIFY")
        assert RESERVED_ENV_VAR_PREFIXES == ("FARNA_CONTROL_", "GIT_")

    def test_modulo_prefix_family_denied(self) -> None:
        assert is_reserved_env_var("FARNA_CONTROL_RUN_ID")
        assert is_reserved_env_var("FARNA_CONTROL_OPENCODE_API_KEY")

    def test_application_credential_is_allowed(self) -> None:
        assert not is_reserved_env_var("OPENCODE_API_KEY")
        assert not is_reserved_env_var("STRIPE_API_KEY")


class TestTargetEnvVarValidation:
    def test_valid_name_canonical(self) -> None:
        # The canonical form is UPPERCASE (server-side canonicalisation —
        # the UNIQUE constraint must be case-variant-proof).
        assert validate_target_env_var("OPENCODE_API_KEY") == "OPENCODE_API_KEY"
        assert validate_target_env_var(" _var1 ") == "_VAR1"
        assert validate_target_env_var("opencode_api_key") == "OPENCODE_API_KEY"

    def test_empty_rejected(self) -> None:
        with pytest.raises(BindingValidationError):
            validate_target_env_var("   ")

    @pytest.mark.parametrize("bad", ["OPEN-API-KEY", "MY.VAR", "1VAR", "HAVE SPACE"])
    def test_malformed_characters_rejected(self, bad: str) -> None:
        with pytest.raises(BindingValidationError):
            validate_target_env_var(bad)

    def test_overlong_rejected(self) -> None:
        with pytest.raises(BindingValidationError):
            validate_target_env_var("A" * 129)

    def test_reserved_rejected(self) -> None:
        with pytest.raises(BindingValidationError, match="reserved"):
            validate_target_env_var("FARNA_CONTROL_API_KEY")
        with pytest.raises(BindingValidationError, match="reserved"):
            validate_binding_pair(target_env_var="GIT_PROXY_COMMAND", source_field="api_key", provider="openai")

    def test_unknown_source_field_rejected(self) -> None:
        with pytest.raises(BindingValidationError, match="known credential field"):
            validate_binding_pair(target_env_var="AZURE_KEY", source_field="root_password", provider="openai")

    def test_unresolvable_rich_field_rejected(self) -> None:
        """Fields the backend write path never stores must fail at SAVE time.

        The secrets backend stores exactly ``{"api_key": ...}`` per backend; a
        save-time-accepted ``aws_access_key_id`` would be a provision-time
        resolution failure every run (the trap save validation exists to
        prevent).
        """
        with pytest.raises(BindingValidationError, match="known credential field"):
            validate_binding_pair(target_env_var="AWS_KEY", source_field="aws_access_key_id", provider="bedrock")


def test_provider_field_surface() -> None:
    """The resolvable surface is uniformly ``api_key`` (the only stored secret)."""
    for provider in ("openai", "anthropic", "bedrock", "vertexai", "custom"):
        assert set(known_source_fields_for(provider)) == {"api_key"}


class TestErrorCodeMapping:
    """Resolution failures are first-class error codes (the D6 rollback trigger)."""

    def test_registry_entries(self) -> None:
        from farna.core.pipeline_engine.error_codes import ERROR_CODE_REGISTRY

        binding_spec = ERROR_CODE_REGISTRY["sandbox.binding_resolution"]
        assert binding_spec.error_class == "config"
        assert binding_spec.retryable is True
        tier_spec = ERROR_CODE_REGISTRY["sandbox.tier_refused"]
        assert tier_spec.error_class == "config"
        assert tier_spec.retryable is False

    def test_legacy_aliases_map_class_names(self) -> None:
        """Both the node-runner wrapper and the raw core class name resolve."""
        from farna.core.pipeline_engine.error_codes import LEGACY_ALIASES, map_legacy_code

        assert LEGACY_ALIASES["SandboxBindingResolutionError"] == "sandbox.binding_resolution"
        assert LEGACY_ALIASES["SandboxTierRefusedError"] == "sandbox.tier_refused"
        assert map_legacy_code("SandboxBindingResolutionError") == "sandbox.binding_resolution"
        assert map_legacy_code("SandboxTierRefusedError") == "sandbox.tier_refused"

    def test_typed_error_classes_are_sandbox_node_failures(self) -> None:
        """The node raises SandboxNodeFailedError subclasses (A6 propagation).

        Pinned against the SPECIFIC parent class (not ``Exception``) — the
        subclass contract is what routes these through the executor's
        retryable-node-failure handling before the error-code table.
        """
        from farna.core.pipeline_engine.node_runner import (
            SandboxBindingResolutionError,
            SandboxNodeFailedError,
            SandboxTierRefusedError,
        )

        assert issubclass(SandboxBindingResolutionError, SandboxNodeFailedError)
        assert issubclass(SandboxTierRefusedError, SandboxNodeFailedError)
        # The LEGACY_ALIASES keys must be the RAISED class names (the executor
        # maps via ``type(exc).__name__``).
        assert SandboxBindingResolutionError.__name__ == "SandboxBindingResolutionError"
        assert SandboxTierRefusedError.__name__ == "SandboxTierRefusedError"


def test_precedence_runner_bindings_stay_host_side_behind_broker_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runner bindings never enter the container; the node env_vars_extra still wins."""
    monkeypatch.delenv("FARNA_CONTROL_OPENCODE_API_KEY", raising=False)
    from farna.core.egress_broker import (
        EGRESS_BROKER_TOKEN_ENV,
        EgressBrokerBindingUnsupportedError,
        default_egress_broker,
        reset_default_egress_broker,
    )

    reset_default_egress_broker()
    try:
        envs = _build_sandbox_envs(
            run_id="r1",
            pipeline_id="p1",
            org_id="o1",
            input_json="{}",
            sandbox_mode="llm",
            env_vars_extra={"CUSTOM": "node"},
            runner_bindings={"OPENCODE_API_KEY": "stanza-key"},
        )
        assert envs["FARNA_CONTROL_RUN_ID"] == "r1"
        assert "FARNA_CONTROL_OPENCODE_API_KEY" not in envs
        assert envs["CUSTOM"] == "node"
        assert "OPENCODE_API_KEY" not in envs
        assert "stanza-key" not in envs.values()
        assert EGRESS_BROKER_TOKEN_ENV in envs
        assert envs["FARNA_CONTROL_ORG_ID"] == "o1"
        host_credentials = default_egress_broker().resolve_host_credentials(
            envs[EGRESS_BROKER_TOKEN_ENV],
            run_id="r1",
            audience="model-egress",
        )
        assert host_credentials == {"OPENCODE_API_KEY": "stanza-key"}

        with pytest.raises(EgressBrokerBindingUnsupportedError, match="script-mode sandbox"):
            _build_sandbox_envs(
                run_id="r2",
                pipeline_id="p2",
                org_id="o2",
                input_json="{}",
                sandbox_mode="script",
                env_vars_extra={},
                runner_bindings={"OPENCODE_API_KEY": "v"},
            )
    finally:
        reset_default_egress_broker()


def test_sandbox_exceptions_are_single_definitions():
    """FAR-1085 / FAR-3302: exactly ONE class per exception — no duplicated definitions.

    Duplicated exception classes break isinstance/except matching across
    modules (the FAR-996/997 lesson).  node_runner must re-export the
    canonical classes from sandbox_errors, and the capacity exception must be
    the same class from every import path (executor, node_inflight, node_runner).
    """
    from farna.core.pipeline_engine import executor, node_inflight, node_runner, sandbox_errors
    from farna.core.pipeline_engine.executor_parts import run_shape, support

    assert node_runner.SandboxNodeFailedError is sandbox_errors.SandboxNodeFailedError
    assert node_runner.SandboxTierRefusedError is sandbox_errors.SandboxTierRefusedError
    canonical_capacity = sandbox_errors.SandboxCapacityExceededError
    assert executor.SandboxCapacityExceededError is canonical_capacity
    assert support.SandboxCapacityExceededError is canonical_capacity
    assert run_shape.SandboxCapacityExceededError is canonical_capacity
    assert node_inflight.SandboxCapacityExceededError is canonical_capacity
    assert node_runner.SandboxCapacityExceededError is canonical_capacity


def test_sandbox_capacity_exception_cross_module_catchable():
    """FAR-3302: a capacity refusal raised via node_inflight IS caught by the
    executor-side spelling, and a resume-path refusal is the same class.

    Before unification the two classes shared a name while being distinct types,
    so isinstance/except matching silently failed across the dispatch seam and
    the resume path.
    """
    from farna.core.pipeline_engine import executor, node_inflight, sandbox_errors

    seam_refusal = node_inflight.SandboxCapacityExceededError("Runner dispatch denied: org at capacity")
    assert isinstance(seam_refusal, executor.SandboxCapacityExceededError)
    assert isinstance(seam_refusal, sandbox_errors.SandboxNodeFailedError)

    with pytest.raises(executor.SandboxCapacityExceededError) as caught:
        raise seam_refusal
    assert caught.value is seam_refusal

    resume_refusal = executor.SandboxCapacityExceededError(uuid.uuid4())
    assert isinstance(resume_refusal, node_inflight.SandboxCapacityExceededError)


def test_sandbox_exceptions_cross_module_catchable():
    """FAR-1085: a SandboxTierRefusedError raised via node_runner IS caught by sandbox_errors.

    This is the regression this fix exists for — before unification, the
    two classes were distinct types and except matching silently failed.
    """
    from farna.core.pipeline_engine import sandbox_errors

    # Raise via the node_runner re-export — this is how runner_dispatch and
    # the executor surface the error.
    from farna.core.pipeline_engine.node_runner import (
        SandboxTierRefusedError as NodeRunnerTier,
    )

    try:
        raise NodeRunnerTier("test refusal")
    except sandbox_errors.SandboxTierRefusedError:
        pass  # expected — caught
    else:
        raise AssertionError("SandboxTierRefusedError raised via node_runner was NOT caught by except sandbox_errors.SandboxTierRefusedError — classes are still duplicated")
