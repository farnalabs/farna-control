"""FAR-3522: bootstrap/bundle typed error codes map to canonical run codes."""

from __future__ import annotations

import logging
import uuid

import pytest

from farna.core.agent_bundle_grants import AgentBundleGrantError
from farna.core.pipeline_engine.error_codes import (
    ERROR_CODE_REGISTRY,
    LEGACY_ALIASES,
    error_code_map_conflicts,
    map_bootstrap_error_code,
    map_legacy_code,
)
from farna.core.pipeline_engine.executor import PipelineExecutor
from farna.core.pipeline_engine.executor_parts.run_execute import _agent_bundle_error_code, _attempt_reset_error_code
from farna.core.pipeline_engine.retry_policy import retry_after_policy


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("agent_bundle_digest_mismatch", "agent_bundle.digest_mismatch"),
        ("agent_bundle.digest_mismatch", "agent_bundle.digest_mismatch"),
        ("agent_bundle_bootstrap_failed", "bootstrap.bootstrapper_failed"),
        ("agent_bundle_bootstrap_timeout", "agent_bundle.unreachable"),
        ("agent_bundle_control_url_unreachable", "agent_bundle.unreachable"),
        ("agent_bundle_control_url_missing", "bootstrap.control_url_missing"),
        ("agent_bundle_control_url_invalid", "bootstrap.control_url_invalid"),
        ("agent_bundle_pin_mismatch", "agent_bundle.auth_failed"),
        ("agent_bundle_version_not_published", "agent_bundle.auth_failed"),
        ("agent_bundle_text_missing", "agent_bundle.invalid"),
        ("bootstrap.digest_mismatch", "bootstrap.digest_mismatch"),
        ("bootstrap.runtime_missing", "bootstrap.runtime_missing"),
        ("bootstrap.version_incompatible", "bootstrap.version_incompatible"),
        ("bootstrap.compile_failed", "bootstrap.compile_failed"),
        ("bootstrap.path_collision", "bootstrap.path_collision"),
    ],
    ids=[
        "legacy-digest-mismatch",
        "canonical-bundle-digest-mismatch",
        "legacy-bootstrap-failed",
        "legacy-bootstrap-timeout",
        "legacy-control-url-unreachable",
        "legacy-control-url-missing",
        "legacy-control-url-invalid",
        "legacy-pin-mismatch",
        "legacy-version-not-published",
        "legacy-text-missing",
        "bootstrap-digest-mismatch",
        "bootstrap-runtime-missing",
        "bootstrap-version-incompatible",
        "bootstrap-compile-failed",
        "bootstrap-path-collision",
    ],
)
def test_bootstrap_error_codes_map_to_registered_canonical_codes(raw: str, canonical: str) -> None:
    assert map_bootstrap_error_code(raw) == canonical
    assert canonical in ERROR_CODE_REGISTRY
    assert map_legacy_code(raw) in ERROR_CODE_REGISTRY


def test_unknown_bootstrap_code_fails_closed_to_generic_bootstrap_failure() -> None:
    assert map_bootstrap_error_code("bootstrap.unknown_future") == "bootstrap.bootstrapper_failed"
    assert map_bootstrap_error_code("agent_bundle_future_code") == "bootstrap.bootstrapper_failed"
    assert map_bootstrap_error_code(None) == "bootstrap.bootstrapper_failed"
    assert not error_code_map_conflicts()


def test_every_bootstrap_alias_target_is_registered() -> None:
    for raw, canonical in LEGACY_ALIASES.items():
        assert canonical in ERROR_CODE_REGISTRY, f"{raw} -> {canonical}"


def test_agent_bundle_error_instance_codes_flow_through_executor() -> None:
    executor = object.__new__(PipelineExecutor)
    for raw, canonical in (
        ("agent_bundle_digest_mismatch", "agent_bundle.digest_mismatch"),
        ("bootstrap.runtime_missing", "bootstrap.runtime_missing"),
        ("agent_bundle_pin_mismatch", "agent_bundle.auth_failed"),
    ):
        exc = AgentBundleGrantError(raw, "detail")
        assert _agent_bundle_error_code(exc) == canonical
        status, error_code, error_detail, _usage, eligible = executor._execute_handle_stream_exceptions(
            exc,
            run_id=uuid.uuid4(),
            node_token_usage=None,
            retry_policy_eligible=True,
        )
        assert status == "failed"
        assert error_code == canonical
        assert eligible is False
        assert "detail" in (error_detail or "")


def test_agent_bundle_errors_stream_operational_outcome_uses_canonical_code() -> None:
    from unittest.mock import MagicMock

    executor = object.__new__(PipelineExecutor)
    broker = MagicMock()
    for raw, canonical in (
        ("bootstrap.digest_mismatch", "bootstrap.digest_mismatch"),
        ("agent_bundle_auth_failed", "agent_bundle.auth_failed"),
        ("bootstrap.runtime_missing", "bootstrap.runtime_missing"),
    ):
        outcome = executor._stream_operational_outcome(
            AgentBundleGrantError(raw, "detail"),
            broker,
            uuid.uuid4(),
            None,
        )
        assert outcome is not None
        assert outcome[0] == "failed"
        assert outcome[1] == canonical


@pytest.mark.parametrize(
    "code",
    [
        "agent_bundle.digest_mismatch",
        "bootstrap.digest_mismatch",
        "agent_bundle.auth_failed",
        "bootstrap.runtime_missing",
        "bootstrap.token_missing",
    ],
)
def test_bootstrap_auth_and_integrity_failures_are_not_retried(code: str) -> None:
    policy = {"on": ["failure"], "max_retries": 3}
    assert retry_after_policy(policy, "failed", code) is None


def test_agent_bundle_unreachable_is_retryable_by_policy() -> None:
    policy = {"on": ["failure"], "max_retries": 3}
    assert retry_after_policy(policy, "failed", "agent_bundle.unreachable") == 3


def test_bootstrap_error_codes_have_registry_specs() -> None:
    for code in (
        "bootstrap.runtime_missing",
        "bootstrap.version_incompatible",
        "bootstrap.compile_failed",
        "bootstrap.check_failed",
        "bootstrap.path_collision",
        "bootstrap.source_invalid",
        "bootstrap.command_missing",
        "bootstrap.wrapper_failed",
        "agent_bundle.unreachable",
        "agent_bundle.auth_failed",
        "agent_bundle.invalid",
        "agent_bundle.too_large",
        "agent_bundle.digest_mismatch",
    ):
        spec = ERROR_CODE_REGISTRY[code]
        assert isinstance(spec.retryable, bool)
        assert spec.guidance


def test_bootstrap_error_handler_logs_without_token_leak(caplog: pytest.LogCaptureFixture) -> None:
    executor = object.__new__(PipelineExecutor)
    with caplog.at_level(logging.WARNING):
        executor._stream_operational_outcome(
            AgentBundleGrantError("bootstrap.digest_mismatch", "raw abort"),
            __import__("unittest.mock").mock.MagicMock(),
            uuid.uuid4(),
            None,
        )
    assert any("pipeline.agent_bundle_bootstrap_failed" in record.message for record in caplog.records)
    assert any(record.__dict__.get("error_code") == "bootstrap.digest_mismatch" for record in caplog.records)


def test_map_bootstrap_error_code_handles_raw_digest_missing_config_and_unknown() -> None:
    assert map_bootstrap_error_code("digest_mismatch") == "bootstrap.digest_mismatch"
    assert map_bootstrap_error_code("missing_config") == "bootstrap.control_url_missing"
    assert map_bootstrap_error_code("unrelated") == "bootstrap.bootstrapper_failed"
    assert map_bootstrap_error_code("bootstrap.unlisted_future") == "bootstrap.bootstrapper_failed"


def test_attempt_reset_error_code_uses_bootstrap_code_before_class_name() -> None:
    assert _attempt_reset_error_code(AgentBundleGrantError("bootstrap.runtime_missing", "x"), None) == "bootstrap.runtime_missing"
    assert _attempt_reset_error_code(ValueError("generic"), None) == "harness.executor_failed"
    assert _attempt_reset_error_code(ValueError("generic"), "provider.code") == "provider.code"
