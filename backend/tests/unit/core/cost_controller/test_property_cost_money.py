"""Property proof of the money arithmetic on the cost path (FAR-3249).

Money is where an error is embarrassing and permanent, and this path has a
precedent for failing silently: a reserved log field crashed *cost seeding* at
INFO level, so every organisation recorded zero cost for weeks while the tests
stayed green because pytest ran at WARNING.

This module proves the arithmetic properties of the ONE function that computes
the run's breakdown and its total together
(:func:`farna.core.cost_controller.breakdown.aggregate.build_cost_breakdown`)
and of the reported-token accumulation
(:func:`farna.core.cost_controller.breakdown.params._record_reported_tokens`):

1. **Additivity** — the total equals the sum of its BILLABLE component amounts
   for ANY component set, and a partition of the set sums to the same total. A
   component whose amount is zero is a PRESENT component, not an absent one,
   and the one documented non-billable entry (an agent's declared self-reported
   cost) is present in the breakdown while contributing nothing to the total.
2. **Order independence and non-negativity** — reordering the components, or
   reordering a list of amounts, never changes the total, and the total is
   never negative.
3. **Token accounting** — every reported token counter is summed exactly once
   per node, and the declared identity ``total == input + output`` holds for
   the accumulated counters; cache-read/cache-write are their own counters and
   are NOT folded into the total.

Numeric type (established, not assumed): the aggregate and the ledger are
``Decimal``. ``build_cost_breakdown`` accumulates a ``Decimal`` total over
per-component ``Decimal`` amounts and quantizes to 6 decimal places; the
formula engine evaluates over ``Decimal`` parameters. The only float on the
money path is the producer boundary (a node's self-reported
``model_cost_usd``, which is coerced with ``Decimal(str(value))`` before any
arithmetic) — no float accumulation happens, so the risk here is per-value
rounding at that boundary, not drift across many runs. The final test below
pins the exactness that choice buys, with a float control showing the drift a
float accumulator would accumulate.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import hypothesis.strategies as st
from hypothesis import given, settings

from farna.core.cost_controller.breakdown.aggregate import build_cost_breakdown
from farna.core.cost_controller.breakdown.formula import evaluate_formula
from farna.core.cost_controller.breakdown.params import (
    CALCULATED_ALLOWED_IDENTS,
    CostComponentConfig,
    RunCostTelemetry,
    _record_reported_tokens,
)

#: The quantization the aggregate applies to every amount and to the total.
_QUANT = Decimal("0.000001")

#: `rate * wall_clock_hours` for every generated component keeps the amounts
#: far below ``COST_COLUMN_CAP`` (10**8 - 1e-6) so the flat total clamp — the
#: ONE documented exception to ``total == sum`` — never interferes here.
_RATE_STRATEGY = st.decimals(min_value=Decimal("0.000001"), max_value=Decimal(1000), places=6)
_HOURS_STRATEGY = st.decimals(min_value=Decimal("0.000001"), max_value=Decimal(100), places=6)


def _telemetry(hours: Decimal) -> RunCostTelemetry:
    """Telemetry with a wall-clock elapsed time expressed in whole seconds."""
    return RunCostTelemetry(wall_clock_elapsed_s=hours * Decimal(3600))


def _component(index: int, rate: Decimal, *, enabled: bool = True) -> CostComponentConfig:
    """A calculated component charged at ``rate`` per wall-clock hour."""
    return CostComponentConfig(
        name=f"component_{index}",
        display_name=f"Component {index}",
        kind="calculated",
        rate_usd=rate,
        formula="rate * wall_clock_hours",
        enabled=enabled,
        sort_order=index,
    )


@st.composite
def component_sets(draw: st.DrawFn) -> list[CostComponentConfig]:
    """A component set of 1-5 members, at most one of them charging exactly zero.

    The zero member is generated rather than filtered so Hypothesis spends its
    budget on distinct sets instead of discarding inputs (``filter_too_much``).
    ``zero_index == -1`` means no zero component in this example.
    """
    count = draw(st.integers(min_value=1, max_value=5))
    zero_index = draw(st.integers(min_value=-1, max_value=count - 1))
    components: list[CostComponentConfig] = []
    for index in range(count):
        rate = Decimal(0) if index == zero_index else draw(_RATE_STRATEGY)
        components.append(_component(index, rate))
    return components


def _amounts(breakdown: list[dict[str, Any]]) -> list[Decimal]:
    """The per-entry amounts as Decimals (the serialized 6dp strings)."""
    return [Decimal(str(entry["amount_usd"])) for entry in breakdown]


class TestMoneyIsDecimal:
    """The money path is Decimal, so sums are exact rather than float-accumulated."""

    @given(hours=_HOURS_STRATEGY, rate=_RATE_STRATEGY)
    @settings(max_examples=50, deadline=None)
    def test_breakdown_total_is_a_decimal(self, hours: Decimal, rate: Decimal) -> None:
        _breakdown, total = build_cost_breakdown(_telemetry(hours), [_component(0, rate)])

        assert isinstance(total, Decimal)
        assert not isinstance(total, float)
        assert total.as_tuple().exponent >= -6

    @given(hours=_HOURS_STRATEGY, rate=_RATE_STRATEGY)
    @settings(max_examples=50, deadline=None)
    def test_formula_engine_evaluates_to_a_decimal(self, hours: Decimal, rate: Decimal) -> None:
        result = evaluate_formula(
            "rate * wall_clock_hours",
            {"rate": rate, "wall_clock_hours": hours},
            CALCULATED_ALLOWED_IDENTS,
        )

        assert isinstance(result, Decimal)
        assert result == rate * hours


class TestAdditivity:
    """The total is exactly the sum of its component amounts, for any set."""

    @given(components=component_sets(), hours=_HOURS_STRATEGY)
    @settings(max_examples=120, deadline=None)
    def test_total_equals_the_sum_of_every_component_amount(self, components: list[CostComponentConfig], hours: Decimal) -> None:
        breakdown, total = build_cost_breakdown(_telemetry(hours), components)

        assert total == sum(_amounts(breakdown), Decimal(0))
        assert total >= 0
        # No enabled component is silently dropped from the breakdown.
        assert len(breakdown) == len(components)

    @given(components=component_sets(), hours=_HOURS_STRATEGY)
    @settings(max_examples=80, deadline=None)
    def test_a_partition_of_the_set_sums_to_the_whole(self, components: list[CostComponentConfig], hours: Decimal) -> None:
        telemetry = _telemetry(hours)
        _full, whole = build_cost_breakdown(telemetry, components)
        split = len(components) // 2
        left = list(components[:split])
        right = list(components[split:])

        _left_breakdown, left_total = build_cost_breakdown(telemetry, left)
        _right_breakdown, right_total = build_cost_breakdown(telemetry, right)

        assert left_total + right_total == whole

    @given(hours=_HOURS_STRATEGY)
    @settings(max_examples=50, deadline=None)
    def test_a_zero_component_is_present_not_absent(self, hours: Decimal) -> None:
        telemetry = _telemetry(hours)
        zero_breakdown, zero_total = build_cost_breakdown(telemetry, [_component(0, Decimal(0))])
        empty_breakdown, empty_total = build_cost_breakdown(telemetry, [])

        # A zero component IS a component: it renders, with a zero amount ...
        assert len(zero_breakdown) == 1
        assert zero_breakdown[0]["amount_usd"] == "0.000000"
        assert zero_breakdown[0]["component"] == "component_0"
        # ... while an absent component simply is not there.
        assert not empty_breakdown
        # The two states share a total but are distinguishable by the breakdown.
        assert zero_total == empty_total
        assert zero_total == Decimal(0)

    def test_a_self_reported_component_is_present_but_not_billable(self) -> None:
        """The one documented exclusion: declared money renders but never sums.

        ``total == sum(billable amounts)`` is the pinned invariant (FAR-1780) —
        the agent's own declared cost is a ``billable: false`` entry, so it is
        never silently dropped from the breakdown and never inflates the total.
        """
        telemetry = RunCostTelemetry(
            wall_clock_elapsed_s=Decimal(3600),
            reported={"model_cost_usd": Decimal("2.25")},
            raw_reported={"node_1": 2.25},
            eligible_sandbox_node_count=1,
        )
        components = [
            _component(0, Decimal(1)),
            CostComponentConfig(
                name="model_tokens",
                display_name="Model cost (self-reported)",
                kind="self_reported",
                report_key="model_cost_usd",
                sort_order=1,
            ),
        ]

        breakdown, total = build_cost_breakdown(telemetry, components)
        billable_amounts = [Decimal(str(entry["amount_usd"])) for entry in breakdown if entry.get("billable", True)]

        assert len(breakdown) == 2
        assert breakdown[1]["billable"] is False
        assert breakdown[1]["amount_usd"] == "2.250000"
        assert total == sum(billable_amounts, Decimal(0))
        assert total == Decimal("1.000000")


class TestOrderAndDrift:
    """Reordering never changes a sum, and sums stay non-negative."""

    @given(components=component_sets(), hours=_HOURS_STRATEGY)
    @settings(max_examples=60, deadline=None)
    def test_component_order_does_not_change_the_total(self, components: list[CostComponentConfig], hours: Decimal) -> None:
        telemetry = _telemetry(hours)

        _forward, forward_total = build_cost_breakdown(telemetry, components)
        _reversed, reversed_total = build_cost_breakdown(telemetry, list(reversed(components)))

        assert forward_total == reversed_total

    @given(
        amounts=st.lists(
            st.decimals(min_value=Decimal(0), max_value=Decimal(1000000), places=6),
            min_size=0,
            max_size=200,
        )
    )
    @settings(max_examples=60, deadline=None)
    def test_repeated_summation_is_exact_and_order_independent(self, amounts: list[Decimal]) -> None:
        forward = sum(amounts, Decimal(0))
        backward = sum(reversed(amounts), Decimal(0))

        assert forward == backward
        assert forward == sum(sorted(amounts), Decimal(0))
        assert forward >= 0

    def test_decimal_summation_is_exact_where_a_float_accumulator_would_drift(self) -> None:
        """Why the Decimal choice matters: a plain float accumulator drifts.

        This is a control, not a property of a product function — it pins the
        exactness the Decimal path buys at the same shape (a thousand ledger
        increments of one tenth of a cent). A plain ``+=`` accumulator is the
        shape the ledger would have if the column were float; Python 3.12's
        builtin ``sum`` is compensated, so the loop is deliberate.
        """
        decimal_total = sum([Decimal("0.1")] * 1000, Decimal(0))
        float_total = 0.0
        for _ in range(1000):
            float_total += 0.1

        assert decimal_total == Decimal("100.0")
        assert float_total != 100.0


@st.composite
def token_nodes(draw: st.DrawFn) -> list[tuple[int, int, int, int]]:
    """Producer-shaped ``(input, output, cache_read, cache_write)`` token nodes."""
    count = draw(st.integers(min_value=1, max_value=8))
    nodes: list[tuple[int, int, int, int]] = []
    for _ in range(count):
        nodes.append(
            (
                draw(st.integers(min_value=0, max_value=10**6)),
                draw(st.integers(min_value=0, max_value=10**6)),
                draw(st.integers(min_value=0, max_value=10**5)),
                draw(st.integers(min_value=0, max_value=10**4)),
            )
        )
    return nodes


def _token_entry(input_tokens: int, output_tokens: int, cache_read: int, cache_write: int, *, total: int | None = None) -> dict[str, int]:
    """One enriched-union entry carrying the reported-token family.

    ``total`` defaults to the producer contract's identity, ``input + output``.
    """
    return {
        "reported_input_tokens": input_tokens,
        "reported_output_tokens": output_tokens,
        "reported_total_tokens": input_tokens + output_tokens if total is None else total,
        "reported_cache_read_tokens": cache_read,
        "reported_cache_write_tokens": cache_write,
    }


def _accumulate(telemetry: RunCostTelemetry, nodes: list[tuple[int, int, int, int]]) -> None:
    """Fold every node into *telemetry* exactly once, in the given order."""
    for input_tokens, output_tokens, cache_read, cache_write in nodes:
        _record_reported_tokens(telemetry, _token_entry(input_tokens, output_tokens, cache_read, cache_write))


class TestReportedTokenAccounting:
    """Prompt + completion + cached are each counted once, as the code declares."""

    @given(nodes=token_nodes())
    @settings(max_examples=100, deadline=None)
    def test_each_token_counter_is_summed_exactly_once_per_node(self, nodes: list[tuple[int, int, int, int]]) -> None:
        telemetry = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))
        _accumulate(telemetry, nodes)

        expected_input = sum(node[0] for node in nodes)
        expected_output = sum(node[1] for node in nodes)
        expected_cache_read = sum(node[2] for node in nodes)
        expected_cache_write = sum(node[3] for node in nodes)

        assert telemetry.tokens_input_reported == expected_input
        assert telemetry.tokens_output_reported == expected_output
        assert telemetry.tokens_cache_read_reported == expected_cache_read
        assert telemetry.tokens_cache_write_reported == expected_cache_write

    @given(nodes=token_nodes())
    @settings(max_examples=100, deadline=None)
    def test_declared_total_identity_holds_across_the_accumulation(self, nodes: list[tuple[int, int, int, int]]) -> None:
        """``total == input + output`` as the aggregate declares it.

        The identity is the producer contract pinned in
        ``aggregate._check_calculated`` (``tokens_total_reported !=
        tokens_input_reported + tokens_output_reported`` is the inconsistency
        signal). Cache tokens are a SEPARATE counter and are never folded into
        the total — counted once, in the counter that names them.
        """
        telemetry = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))
        _accumulate(telemetry, nodes)

        assert telemetry.tokens_total_reported == telemetry.tokens_input_reported + telemetry.tokens_output_reported
        assert telemetry.tokens_total_reported == sum(node[0] + node[1] for node in nodes)

    @given(nodes=token_nodes())
    @settings(max_examples=60, deadline=None)
    def test_accumulation_is_order_independent(self, nodes: list[tuple[int, int, int, int]]) -> None:
        forward = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))
        backward = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))

        _accumulate(forward, nodes)
        _accumulate(backward, list(reversed(nodes)))

        assert forward.tokens_input_reported == backward.tokens_input_reported
        assert forward.tokens_output_reported == backward.tokens_output_reported
        assert forward.tokens_total_reported == backward.tokens_total_reported
        assert forward.tokens_cache_read_reported == backward.tokens_cache_read_reported
        assert forward.tokens_cache_write_reported == backward.tokens_cache_write_reported

    @given(nodes=token_nodes(), hours=_HOURS_STRATEGY)
    @settings(max_examples=60, deadline=None)
    def test_a_consistent_report_is_never_flagged_and_renders_the_same_sums(self, nodes: list[tuple[int, int, int, int]], hours: Decimal) -> None:
        telemetry = _telemetry(hours)
        _accumulate(telemetry, nodes)

        breakdown, _total = build_cost_breakdown(telemetry, [_component(0, Decimal(1))])
        basis = breakdown[0]["basis"]

        expected_input = sum(node[0] for node in nodes)
        expected_output = sum(node[1] for node in nodes)
        assert basis["tokens_input_reported"] == expected_input
        assert basis["tokens_output_reported"] == expected_output
        assert basis["tokens_total_reported"] == expected_input + expected_output
        assert basis["tokens_cache_read_reported"] == sum(node[2] for node in nodes)
        assert basis["tokens_cache_write_reported"] == sum(node[3] for node in nodes)
        assert "tokens_reported_inconsistent" not in basis

    def test_cache_tokens_are_not_added_into_the_total(self) -> None:
        """A cache-heavy report whose total is prompt+completion stays consistent."""
        telemetry = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))
        _record_reported_tokens(telemetry, _token_entry(100, 50, cache_read=900, cache_write=7))

        breakdown, _total = build_cost_breakdown(telemetry, [_component(0, Decimal(1))])
        basis = breakdown[0]["basis"]

        assert telemetry.tokens_total_reported == 150
        assert telemetry.tokens_cache_read_reported == 900
        assert "tokens_reported_inconsistent" not in basis

    def test_total_that_includes_cache_is_flagged_inconsistent(self) -> None:
        """The declared identity is prompt+completion only; a cache-inflated
        total is surfaced as inconsistent rather than silently rendered."""
        telemetry = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))
        _record_reported_tokens(telemetry, _token_entry(100, 50, cache_read=40, cache_write=0, total=190))

        breakdown, _total = build_cost_breakdown(telemetry, [_component(0, Decimal(1))])

        assert breakdown[0]["basis"]["tokens_reported_inconsistent"] is True

    @given(
        input_tokens=st.integers(min_value=0, max_value=10**6),
        output_tokens=st.integers(min_value=0, max_value=10**6),
    )
    @settings(max_examples=50, deadline=None)
    def test_a_partial_report_is_flagged(self, input_tokens: int, output_tokens: int) -> None:
        """A total that disagrees with input+output is a partial/inconsistent report."""
        telemetry = RunCostTelemetry(wall_clock_elapsed_s=Decimal(0))
        _record_reported_tokens(
            telemetry,
            _token_entry(input_tokens, output_tokens, cache_read=0, cache_write=0, total=input_tokens + output_tokens + 1),
        )

        breakdown, _total = build_cost_breakdown(telemetry, [_component(0, Decimal(1))])

        assert breakdown[0]["basis"]["tokens_reported_inconsistent"] is True


def test_disabled_components_never_contribute() -> None:
    """A disabled component is absent from both the breakdown and the total."""
    components = [_component(0, Decimal("2.5"), enabled=False), _component(1, Decimal("4.5"))]

    breakdown, total = build_cost_breakdown(_telemetry(Decimal(1)), components)

    assert len(breakdown) == 1
    assert breakdown[0]["component"] == "component_1"
    assert total == Decimal("4.500000")
    assert total == sum(_amounts(breakdown), Decimal(0))
