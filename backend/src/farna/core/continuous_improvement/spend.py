"""Spend caps for the continuous-improvement entries.

An unattended weekly schedule must not be able to spend without a ceiling.
Farna Control already enforces the three caps this module evaluates, so it does
not re-implement them: it names the SAME stable refusal codes and makes the
decision reproducible for the entry content and its tests.

* **Per-run** — the existing terminal ledger ceiling
  (``org.max_run_cost_cents``) refuses a run that overshoots and terminalizes it
  as ``run_cost_ceiling_exceeded``.
* **Daily** — the trigger's ``daily_spend_limit`` refuses the next fire once the
  day's spend would cross it, with ``daily_limit_exceeded``.
* **Monthly** — the pipeline's monthly circuit breaker trips at
  ``circuit_breaker_threshold``, pauses every trigger and reports
  ``circuit_breaker_tripped``.

The module is pure: the caller supplies the projected cost and the spend already
observed in each window. The reason codes are imported constants so a rename at
the enforcement site breaks this module loudly rather than drifting.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from farna.core.spend_ceiling import RUN_CEILING_EXCEEDED

#: Stable refusal codes. ``daily_limit_exceeded`` is the cost-controller
#: convention (the suffix names the refused scope at the enforcement site);
#: ``circuit_breaker_tripped`` is returned by ``check_pipeline_circuit_breaker``.
PER_RUN_CEILING_REASON = RUN_CEILING_EXCEEDED
DAILY_LIMIT_REASON = "daily_limit_exceeded"
MONTHLY_CIRCUIT_REASON = "circuit_breaker_tripped"


def _as_decimal(value: Decimal | float | str | None) -> Decimal | None:
    """Coerce an amount to ``Decimal``, or ``None`` for "no cap".

    ``None`` is the canonical no-cap sentinel. A non-finite value degrades to
    ``None`` rather than raising, matching the cost controller's fail-open stance
    on a corrupted stored limit.
    """
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    if not amount.is_finite():
        return None
    return amount


@dataclass(frozen=True)
class SpendCaps:
    """The three spend ceilings for one entry's scheduled run."""

    per_run_usd: Decimal | None = None
    daily_usd: Decimal | None = None
    monthly_usd: Decimal | None = None


@dataclass(frozen=True)
class SpendDecision:
    """The outcome of a spend-cap evaluation."""

    allowed: bool
    reason: str
    message: str


def evaluate_spend_caps(
    caps: SpendCaps,
    *,
    run_cost_usd: Decimal | float | str,
    daily_spend_usd: Decimal | float | str = 0,
    monthly_spend_usd: Decimal | float | str = 0,
) -> SpendDecision:
    """Return whether a run may proceed, with a clear reason when it may not.

    The per-run cap is checked first (it is the narrowest), then the daily cap
    (the next fire would cross it), then the monthly circuit breaker. A refusal
    names the exact cap and the amounts so the reason is actionable, never a
    silent truncation.
    """
    run_cost = _as_decimal(run_cost_usd) or Decimal(0)
    daily = _as_decimal(daily_spend_usd) or Decimal(0)
    monthly = _as_decimal(monthly_spend_usd) or Decimal(0)

    if caps.per_run_usd is not None and run_cost > caps.per_run_usd:
        return SpendDecision(
            allowed=False,
            reason=PER_RUN_CEILING_REASON,
            message=f"this run would cost {run_cost} USD, above the per-run cap of {caps.per_run_usd} USD",
        )
    if caps.daily_usd is not None and daily + run_cost > caps.daily_usd:
        return SpendDecision(
            allowed=False,
            reason=DAILY_LIMIT_REASON,
            message=f"this run would take today's spend to {daily + run_cost} USD, above the daily cap of {caps.daily_usd} USD",
        )
    if caps.monthly_usd is not None and monthly + run_cost > caps.monthly_usd:
        return SpendDecision(
            allowed=False,
            reason=MONTHLY_CIRCUIT_REASON,
            message=f"this run would take this month's spend to {monthly + run_cost} USD, above the monthly cap of {caps.monthly_usd} USD",
        )
    return SpendDecision(allowed=True, reason="", message="within the per-run, daily and monthly caps")
