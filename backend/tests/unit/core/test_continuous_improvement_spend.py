"""FAR-2939 — the continuous-improvement spend caps refuse with a clear reason.

The entries reuse the existing per-run, daily and monthly mechanisms. This test
pins that the shared evaluator returns the SAME stable refusal codes the
enforcement sites use, so a cap can never silently truncate.
"""

from __future__ import annotations

from decimal import Decimal

from farna.core.continuous_improvement.spend import (
    DAILY_LIMIT_REASON,
    MONTHLY_CIRCUIT_REASON,
    PER_RUN_CEILING_REASON,
    SpendCaps,
    evaluate_spend_caps,
)
from farna.core.spend_ceiling import RUN_CEILING_EXCEEDED


def test_reason_codes_match_the_enforcement_sites() -> None:
    assert PER_RUN_CEILING_REASON == RUN_CEILING_EXCEEDED
    assert RUN_CEILING_EXCEEDED == "run_cost_ceiling_exceeded"
    assert DAILY_LIMIT_REASON == "daily_limit_exceeded"
    assert MONTHLY_CIRCUIT_REASON == "circuit_breaker_tripped"


def test_within_caps_allows_the_run() -> None:
    caps = SpendCaps(per_run_usd=Decimal(5), daily_usd=Decimal(25), monthly_usd=Decimal(100))
    decision = evaluate_spend_caps(caps, run_cost_usd=Decimal(1), daily_spend_usd=Decimal(4), monthly_spend_usd=Decimal(50))
    assert decision.allowed
    assert not decision.reason


def test_per_run_cap_refuses_first() -> None:
    caps = SpendCaps(per_run_usd=Decimal(5), daily_usd=Decimal(25))
    decision = evaluate_spend_caps(caps, run_cost_usd=Decimal(6), daily_spend_usd=Decimal(0))
    assert not decision.allowed
    assert decision.reason == PER_RUN_CEILING_REASON
    assert "per-run cap" in decision.message


def test_daily_cap_refuses_when_the_next_run_crosses_it() -> None:
    caps = SpendCaps(daily_usd=Decimal(25))
    decision = evaluate_spend_caps(caps, run_cost_usd=Decimal(5), daily_spend_usd=Decimal(21))
    assert not decision.allowed
    assert decision.reason == DAILY_LIMIT_REASON
    assert "daily cap" in decision.message


def test_monthly_cap_refuses_when_the_next_run_crosses_it() -> None:
    caps = SpendCaps(monthly_usd=Decimal(100))
    decision = evaluate_spend_caps(caps, run_cost_usd=Decimal(5), monthly_spend_usd=Decimal(96))
    assert not decision.allowed
    assert decision.reason == MONTHLY_CIRCUIT_REASON
    assert "monthly cap" in decision.message


def test_absent_cap_means_unlimited() -> None:
    decision = evaluate_spend_caps(SpendCaps(), run_cost_usd=Decimal(1000000), daily_spend_usd=Decimal(1000000))
    assert decision.allowed


def test_invalid_amounts_are_treated_as_zero_or_unlimited() -> None:
    assert evaluate_spend_caps(SpendCaps(per_run_usd=Decimal(5)), run_cost_usd=None).allowed  # type: ignore[arg-type]
    assert evaluate_spend_caps(SpendCaps(), run_cost_usd="not-a-number").allowed  # type: ignore[arg-type]
    assert evaluate_spend_caps(SpendCaps(), run_cost_usd=float("inf")).allowed  # type: ignore[arg-type]
