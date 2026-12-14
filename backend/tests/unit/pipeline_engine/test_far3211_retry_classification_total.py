"""FAR-3211: prove the retry/error classification is TOTAL and refusals never retry.

Precedent (FAR-2006): an evening of provider authentication and billing failures
was retried, burning 11.3 slot-hours on attempts that were guaranteed to fail.
Two explicit, non-retryable provider categories (``provider.authentication`` /
``provider.billing``, plus the equally-permanent ``model.insufficient_funds``)
were introduced to stop that. This module proves the resulting classification
is total and that a non-retryable refusal is never retried, for any attempt
number. Rung invariance is structural: the retry decision is a function of the
error code alone and neither run-level path accepts a rung/fallback position.

The taxonomy is established against the WRITE SITES, not display names:

* ``model_backend_errors._SIGNATURE_PATTERNS`` -> the codes
  ``classify_provider_error`` writes onto a run when it scans retained stdout;
* ``error_codes.LEGACY_ALIASES`` -> the raw exception-class / snake_case
  spellings the executor publishes via ``type(exc).__name__`` and canonicalises
  through ``map_legacy_code`` (the documented failure mode collapsed these to
  ``harness.unknown`` and hid the two commonest modes);
* ``retry_policy.sandbox_failure_error_code`` -> the code a caught sandbox
  failure's own class resolves to;
* ``error_codes.ERROR_CODE_REGISTRY`` -> the canonical dotted codes written
  directly.

Properties pinned here:

1. A non-retryable refusal is never retried (run transient-fence path, run
   policy path, and the node-level inline selector), at any attempt. Rung
   invariance is structural: neither run-level path takes a rung/fallback-position
   argument, so the verdict is identical by construction rather than sampled.
4. Classification is TOTAL: every code the executor can write has a declared
   retry decision; a new undeclared classifier code fails the totality guard.
5. An unclassifiable error follows an explicit, stated default. The defaults are
   NOT uniform and are each pinned at their own site: the registry taxonomy is
   fail-SAFE (``harness.unknown`` is non-retryable, non-notifying) while the
   transient-fence / provider-classifier helpers are fail-OPEN (an unknown code
   is not a refusal, so the caller's existing retry behaviour is preserved).
"""

from __future__ import annotations

import re
from collections import defaultdict

import pytest

from farna.core.pipeline_engine import error_codes as ec
from farna.core.pipeline_engine import model_backend_errors as mbe
from farna.core.pipeline_engine import retry_policy as rp
from farna.core.pipeline_engine.node_runner import (
    SandboxBindingResolutionError,
    SandboxCapacityExceededError,
    SandboxQueueTimeoutError,
    SandboxRateLimitedError,
)
from farna.core.pipeline_engine.retry_compensation import NodeRetryPolicy
from farna.core.pipeline_engine.runtime_retry import (
    _classify_attempt,
    _should_retry,
    failure_event,
)
from farna.core.pipeline_engine.sandbox_errors import (
    SandboxNodeFailedError,
    SandboxTierRefusedError,
)

#: Attempt numbers explored: first attempt plus a spread of retries, including
#: past any class cap, so "never retried for any attempt count" is exercised.
#: There is deliberately no rung axis: the retry decision is a function of the
#: error code alone and neither run-level path accepts a rung/fallback position,
#: so rung invariance is structural rather than a sampled dimension.
ATTEMPTS: tuple[int, ...] = (1, 2, 3, 5, 10)

#: A budget large enough that the policy/transport budget never binds the
#: decision under test — only the error-code classification should.
BIG_BUDGET = 99

#: The provider refusal codes that are permanently non-retryable. Union of the
#: shared constant the node-level selector and both run-level paths read with
#: the run-level narrowing set (which keeps the pre-existing ``model_disabled``
#: exclusion).
REFUSAL_CODES: frozenset[str] = frozenset(mbe.NON_RETRYABLE_PROVIDER_CODES | rp._NEVER_RETRYABLE_PROVIDER_CODES)

#: The exact retained-stdout / stderr text that classifies to each refusal code.
#: These are the strings the executor actually hands the classifier.
_REFUSAL_TEXT: dict[str, str] = {
    "provider.authentication": 'HTTP 401 "This API key has expired"',
    "provider.billing": 'HTTP 402 "Insufficient account funds"',
    "model.insufficient_funds": ('{"type":"error","error":{"name":"APIError","data":{"message":"Upstream request failed: Insufficient account funds","statusCode":402}}}'),
}


# ---------------------------------------------------------------------------
# Helpers: the taxonomy as defined at the write sites
# ---------------------------------------------------------------------------
def _classifier_output_codes() -> set[str]:
    """Every error code ``classify_provider_error`` can write (the write site)."""
    return {code for _pattern, code in mbe._SIGNATURE_PATTERNS}


def _undeclared_classifier_codes() -> set[str]:
    """Classifier output codes that have NO registry entry (no retry decision)."""
    return {code for code in _classifier_output_codes() if code not in ec.ERROR_CODE_REGISTRY}


def _run_transient_retry(code: str, attempt: int) -> bool:
    """Would the run-level transient fence re-dispatch a run failing with *code*?"""
    return rp._can_fenced_requeue(
        attempt,
        BIG_BUDGET,
        False,
        False,
        True,
        True,
        error_code=code,
    )


def _run_policy_retry(code: str) -> bool:
    """Would an all-events ``retry_policy`` re-dispatch a failed run with *code*?"""
    return rp.retry_after_policy({"max_retries": BIG_BUDGET}, "failed", code) is not None


# ---------------------------------------------------------------------------
# Establish first: the write-site taxonomy (asserted, not narrated)
# ---------------------------------------------------------------------------
def test_classifier_output_codes_are_all_declared() -> None:
    """Every code the stdout scanner can emit has a registered retry decision."""
    assert not _undeclared_classifier_codes()
    for code in _classifier_output_codes():
        spec = ec.ERROR_CODE_REGISTRY[code]
        assert isinstance(spec.retryable, bool)


def test_undeclared_classifier_output_fails_the_totality_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The totality guard WOULD fail on a new classifier code with no decision.

    This proves the guard is live: injecting a signature that emits an
    unregistered code makes ``_undeclared_classifier_codes`` report it, which is
    exactly the assertion ``test_classifier_output_codes_are_all_declared`` makes
    over the real table. A future signature added without a registry entry fails
    here before it can silently collapse to ``harness.unknown``.
    """
    bogus = re.compile(r"FAR3211_NEVER_MATCHES")
    monkeypatch.setattr(mbe, "_SIGNATURE_PATTERNS", [(bogus, "brand.new.undeclared")])
    assert _undeclared_classifier_codes() == {"brand.new.undeclared"}


@pytest.mark.parametrize(
    ("raw_name", "canonical"),
    [
        ("RateLimitError", "provider.rate_limited"),
        ("ProviderUnavailableError", "provider.unavailable"),
        ("AuthenticationError", "provider.authentication"),
        ("APIConnectionError", "provider.connection"),
        ("SandboxNodeFailedError", "sandbox.no_output_json"),
    ],
)
def test_legacy_exception_class_spellings_are_mapped(raw_name: str, canonical: str) -> None:
    """The commonest raw class names resolve to a real code, not ``harness.unknown``.

    The documented failure mode was a collapse-to-unknown that hid these two
    commonest provider failure modes; the aliases below are the write-site fix.
    """
    assert ec.map_legacy_code(raw_name) == canonical
    assert canonical in ec.ERROR_CODE_REGISTRY


@pytest.mark.parametrize(
    "exc",
    [
        SandboxNodeFailedError("x"),
        SandboxTierRefusedError("x"),
        SandboxRateLimitedError("x"),
        SandboxQueueTimeoutError("x"),
        SandboxCapacityExceededError("x"),
        SandboxBindingResolutionError("x"),
    ],
)
def test_sandbox_failure_error_code_never_collapses_to_unknown(exc: Exception) -> None:
    """A caught sandbox failure's OWN code is always a declared code."""
    code = rp.sandbox_failure_error_code(exc)
    assert code != "harness.unknown"
    assert code in ec.ERROR_CODE_REGISTRY


# ---------------------------------------------------------------------------
# Property 1: a non-retryable refusal is never retried, at any attempt
# ---------------------------------------------------------------------------
def test_refusal_codes_are_all_declared_non_retryable() -> None:
    """Every refusal code is a registered, non-retryable code (sanity of the set)."""
    assert REFUSAL_CODES
    for code in sorted(REFUSAL_CODES):
        assert code in ec.ERROR_CODE_REGISTRY
        assert ec.ERROR_CODE_REGISTRY[code].retryable is False


@pytest.mark.parametrize("code", sorted(REFUSAL_CODES))
def test_non_retryable_refusal_never_retried_at_any_attempt(code: str) -> None:
    """A refusal is never retried by either run-level path, at any attempt.

    The verdicts are collected across all attempt numbers; the explicit
    invariance assertion (the verdict tuple is the same every time) proves an
    attempt count can never unlock a retry of a refusal. Rung invariance is
    structural - neither run-level path takes a rung/fallback-position input -
    so there is no rung axis to sample.
    """
    verdicts: set[tuple[bool, bool]] = set()
    for attempt in ATTEMPTS:
        transient = _run_transient_retry(code, attempt)
        policy = _run_policy_retry(code)
        assert transient is False, (code, attempt)
        assert policy is False, (code, attempt)
        verdicts.add((transient, policy))
    # Attempt-invariant: the single verdict is "no retry on either path".
    assert verdicts == {(False, False)}


@pytest.mark.parametrize("code", sorted(mbe.NON_RETRYABLE_PROVIDER_CODES))
def test_node_level_selector_never_retries_a_provider_refusal(code: str) -> None:
    """The node-level inline retry selector never re-executes a provider refusal.

    ``failure_event`` is the gate the per-node / per-edge retry wrapper consults.
    It must return ``None`` for a 401/402 refusal even though the carrier is the
    transient ``SandboxNodeFailedError`` — otherwise an inline retry re-executes
    a failure that can never succeed.
    """
    exc = SandboxNodeFailedError(_REFUSAL_TEXT[code])
    assert mbe.non_retryable_provider_code(str(exc)) == code
    assert failure_event(exc) is None

    policy = NodeRetryPolicy(max_attempts=BIG_BUDGET, backoff_seconds=0.0, events=frozenset({"error", "timeout", "stall"}))
    for attempt in ATTEMPTS:
        outcome = _classify_attempt(None, policy, exc)
        assert outcome.kind == "terminal_failure"
        assert _should_retry(outcome, attempt, policy) is False


# ---------------------------------------------------------------------------
# Property 4: classification is TOTAL (exhaustive decision table + taxonomy)
# ---------------------------------------------------------------------------
#: The documented taxonomy: every ``(error_class, retryable)`` pair the
#: classification MUST decide. This is a hand-maintained golden set, deliberately
#: NOT derived from ``ERROR_CODE_REGISTRY``. The decision table below IS built
#: from the registry, so comparing the table to this literal makes the totality
#: claim falsifiable: a registry entry that is added, removed, renamed (its
#: ``error_class`` changes) or has its ``retryable`` flag flipped leaves a gap
#: between table and expectation and fails until this literal is updated on
#: purpose.
EXPECTED_DECISION_PAIRS: frozenset[tuple[str, bool]] = frozenset(
    {
        ("agent", False),
        ("capacity", True),
        ("config", False),
        ("config", True),
        ("connector", False),
        ("connector", True),
        ("contract", False),
        ("check", False),
        ("harness", False),
        ("harness", True),
        ("hitl", False),
        ("judge", False),
        ("judge", True),
        ("model", False),
        ("model", True),
        ("node", False),
        ("node", True),
        ("provider", False),
        ("provider", True),
        ("run", False),
        ("sandbox", False),
        ("sandbox", True),
        ("scope", False),
        ("script", False),
    }
)


def _build_decision_table() -> dict[tuple[str, bool, int], set[tuple[bool, bool]]]:
    """The (category x retryable x attempt) table, run-level verdicts.

    Each cell collects the ``(transient_fence, policy_path)`` verdict pair of
    every registry code that maps to that cell. A well-defined table has exactly
    one verdict pair per cell (the decision is a function of these axes). There
    is no rung axis: rung invariance is structural (no rung input exists).
    """
    table: dict[tuple[str, bool, int], set[tuple[bool, bool]]] = defaultdict(set)
    for code, spec in ec.ERROR_CODE_REGISTRY.items():
        for attempt in ATTEMPTS:
            key = (spec.error_class, spec.retryable, attempt)
            table[key].add((_run_transient_retry(code, attempt), _run_policy_retry(code)))
    return table


def test_decision_table_verdict_is_a_function_of_the_three_axes() -> None:
    """No (category, retryable, attempt) cell has two different verdicts.

    If two codes in the same category+flag disagreed, the retry decision would
    not be a function of the classification axes and the table would be
    ill-defined — a divergence the exhaustive table exists to surface.
    """
    table = _build_decision_table()
    mixed = {key: verdicts for key, verdicts in table.items() if len(verdicts) > 1}
    assert not mixed


def test_decision_table_is_total_over_the_taxonomy() -> None:
    """Every documented (category, retryable) pair is decided on every attempt.

    The table is built from ``ERROR_CODE_REGISTRY`` while the expectation is the
    independent, hand-maintained ``EXPECTED_DECISION_PAIRS`` golden set crossed
    with every attempt. Because the two sides are derived from different sources,
    a registry entry that is added, removed, renamed or has its retryability
    flipped produces a mismatch here — so this is a real totality guard, not a
    tautology.
    """
    table = _build_decision_table()
    expected = {(category, retryable, attempt) for (category, retryable) in EXPECTED_DECISION_PAIRS for attempt in ATTEMPTS}
    assert set(table) == expected


def test_decision_table_covers_every_known_raw_spelling() -> None:
    """Every raw code the executor can write canonicalises into the table.

    ``known_error_codes`` is the union of registry keys and alias keys (the raw
    spellings the executor publishes). Canonicalising them all must land exactly
    on the registry keys the table is built from — i.e. no raw spelling falls
    outside the taxonomy and resolves silently to ``harness.unknown``.
    """
    canonical = {ec.map_legacy_code(code) for code in ec.known_error_codes()}
    assert canonical == set(ec.ERROR_CODE_REGISTRY)


def test_every_declared_code_has_a_retry_decision() -> None:
    """Each code the executor can write resolves to a spec carrying a retry flag."""
    for code in sorted(ec.known_error_codes()):
        canonical = ec.map_legacy_code(code)
        spec = ec.ERROR_CODE_REGISTRY.get(canonical)
        assert spec is not None, f"{code!r} -> {canonical!r} has no registry entry"
        assert isinstance(spec.retryable, bool), code


# ---------------------------------------------------------------------------
# Property 5: the unclassifiable default, pinned at each site (not uniform)
# ---------------------------------------------------------------------------
def test_registry_taxonomy_default_is_fail_safe() -> None:
    """An unmapped code defaults to ``harness.unknown``: non-retryable, no notify.

    This is the fail-SAFE default of the presentation/analytics taxonomy: an
    unclassified failure is never auto-retried BY the registry-driven verdict
    and never pages anyone.
    """
    code = "totally.undeclared.far3211"
    assert ec.map_legacy_code(code) == "harness.unknown"
    spec = ec.ERROR_CODE_REGISTRY["harness.unknown"]
    assert spec.error_class == "harness"
    assert spec.retryable is False
    assert ec.is_retryable(code) is False
    assert ec.class_for(code) == "harness"
    assert ec.should_notify_terminal_failure(code) is False


def test_transient_fence_default_is_fail_open() -> None:
    """An unmapped code is NOT treated as a refusal by the transient fence.

    ``_is_non_retryable_error_code`` returns False for a code with no registry
    entry, so the fence keeps the caller's existing behaviour (fail-OPEN). This
    is the deliberate opposite of the registry default and is pinned here so a
    future change cannot silently flip it.
    """
    code = "totally.undeclared.far3211"
    assert rp._is_non_retryable_error_code(code) is False
    assert _run_transient_retry(code, 1) is True


def test_node_level_default_is_fail_safe() -> None:
    """An unrecognised exception class is never inline-retried (fail-SAFE)."""
    assert failure_event(ValueError("boom")) is None
    assert failure_event(IndexError("bad index")) is None
    assert failure_event(RuntimeError("generic")) is None


def test_provider_classifier_default_preserves_behaviour() -> None:
    """Text with no provider signature is not a refusal (fail-OPEN, existing path)."""
    assert mbe.classify_provider_error("some unrelated failure text") is None
    assert mbe.non_retryable_provider_code("some unrelated failure text") is None
