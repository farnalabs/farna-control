"""FAR-3247: the run-level and node-level retry selectors must agree on which
provider refusals are non-retryable.

Before this fix ``model_disabled`` was refused at run level (the ``failure``
retry-policy matcher consulted ``NON_RETRYABLE_PROVIDER_CODES`` plus a second,
run-level-only ``_NEVER_RETRYABLE_PROVIDER_CODES``) but retried at node level
(``runtime_retry.failure_event`` consulted only the 3-code set), so an inline
node retry could re-execute a call guaranteed to fail because the model is
switched off. Both selectors now consult the single
``RETRY_REFUSED_PROVIDER_CODES`` set; these tests pin that.
"""

from __future__ import annotations

import pytest

from farna.core.pipeline_engine.error_codes import ERROR_CODE_REGISTRY
from farna.core.pipeline_engine.model_backend_errors import (
    NON_RETRYABLE_PROVIDER_CODES,
    RETRY_REFUSED_PROVIDER_CODES,
    classify_provider_error,
    non_retryable_provider_code,
)
from farna.core.pipeline_engine.node_runner import SandboxNodeFailedError
from farna.core.pipeline_engine.retry_policy import retry_after_policy
from farna.core.pipeline_engine.runtime_retry import failure_event

# One representative retained-output text per retry-refused provider code, in the
# exact shapes the classifier's signature table matches. A new code added to
# RETRY_REFUSED_PROVIDER_CODES without a fixture fails the guard test loudly.
_PROVIDER_TEXT_BY_CODE: dict[str, str] = {
    "provider.authentication": 'HTTP 401 "This API key has expired"',
    "provider.billing": 'HTTP 402 "Insufficient account funds"',
    "model.insufficient_funds": ('{"type":"error","error":{"name":"APIError","data":{"message":"Upstream request failed: Insufficient account funds","statusCode":402}}}'),
    "model_disabled": ('{"type":"error","error":{"name":"APIError","data":{"message":"Model is disabled","statusCode":401}}}'),
}

_FAILURE_POLICY = {"max_retries": 1, "on": ["failure"]}


def test_model_disabled_is_refused_by_both_selectors() -> None:
    """FAR-3247 regression: a disabled model is non-retryable on BOTH paths.

    Pre-fix, ``failure_event`` returned ``"error"`` for this carrier (the node
    path consulted only the 3-code set), so an inline retry re-executed a call
    that can never succeed. The run path already refused it.
    """
    disabled_output = _PROVIDER_TEXT_BY_CODE["model_disabled"]
    assert classify_provider_error(disabled_output) == "model_disabled"

    # Run-level: the failure retry-policy matcher refuses it.
    assert retry_after_policy(_FAILURE_POLICY, "failed", "model_disabled") is None

    # Node-level: the inline retry selector refuses it too.
    assert non_retryable_provider_code(disabled_output) == "model_disabled"
    assert failure_event(SandboxNodeFailedError(disabled_output)) is None


@pytest.mark.parametrize("code", sorted(RETRY_REFUSED_PROVIDER_CODES))
def test_every_run_level_provider_refusal_is_refused_at_node_level(code: str) -> None:
    """Guard: no code the run-level selector refuses may be retried inline.

    This is the assertion that stops a future addition to one selector from
    silently missing the other: both consult ``RETRY_REFUSED_PROVIDER_CODES``,
    and every member must be refused on both paths.
    """
    text = _PROVIDER_TEXT_BY_CODE.get(code)
    assert text is not None, f"no retained-output fixture classifies to {code!r}; add one to keep the retry-selector parity guard complete"
    assert classify_provider_error(text) == code

    assert retry_after_policy(_FAILURE_POLICY, "failed", code) is None
    assert non_retryable_provider_code(text) == code
    assert failure_event(SandboxNodeFailedError(text)) is None


def test_retry_refused_set_is_the_registry_provider_refusals() -> None:
    """The single source is driven by the registry, not a hand-kept list.

    Pins the exact membership so a regression that drops a code (or stops
    filtering on ``retryable``) is caught, and so a future registry
    provider/model non-retryable code is honoured on both selectors.
    """
    assert {
        "provider.authentication",
        "provider.billing",
        "model.insufficient_funds",
        "model_disabled",
    } == RETRY_REFUSED_PROVIDER_CODES
    for code in RETRY_REFUSED_PROVIDER_CODES:
        assert ERROR_CODE_REGISTRY[code].retryable is False
    # Retryable provider codes (they can genuinely recover) are NOT refused.
    for code in ("model.provider_timeout", "model.connection", "model.rate_limited"):
        assert code not in RETRY_REFUSED_PROVIDER_CODES


def test_alert_set_is_a_strict_subset_and_leaves_routing_unchanged() -> None:
    """Separation of concerns: alerting still keys off its own 3-code subset.

    FAR-3247 fixes the RETRY selectors only; the dedicated provider-failure
    alert set is deliberately left at three codes so ``model_disabled`` keeps
    its existing generic-alert routing. This pins that the two concepts did not
    get merged.
    """
    assert NON_RETRYABLE_PROVIDER_CODES < RETRY_REFUSED_PROVIDER_CODES
    assert "model_disabled" not in NON_RETRYABLE_PROVIDER_CODES
