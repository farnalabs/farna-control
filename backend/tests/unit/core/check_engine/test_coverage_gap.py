"""Unit tests for the check coverage-gap signal engine (FAR-381).

Tests the pure, DB-free heuristics and the ``evaluate_coverage_gap`` decision
logic: variant divergence, check differentiation, statistical significance
(``min_runs``), and the gap condition (divergence high + differentiation low =>
``recommended_action="improve_checks"``).
"""

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from farna.core.check_engine.coverage_gap import (
    DEFAULT_DIVERGENCE_THRESHOLD,
    compute_check_differentiation,
    compute_variant_divergence,
    evaluate_coverage_gap,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(
    run_id: uuid.UUID,
    *,
    status: str = "complete",
    variant_id: str | None = "v-1",
    variant_name: str = "variant-a",
    outputs: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=run_id,
        status=status,
        variant_config_snapshot={"variant_id": variant_id, "variant_name": variant_name},
        outputs_json=outputs,
    )


def _check(
    run_id: uuid.UUID,
    check_id: uuid.UUID,
    *,
    score: float | None = None,
    passed: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(run_id=run_id, check_id=check_id, score=score, passed=passed)


def _check_defs(check_id: uuid.UUID, name: str = "check-a") -> dict[Any, str]:
    return {check_id: name}


def _outputs_by_run(runs: list[Any]) -> dict[Any, Any]:
    """The per-run outputs mapping (FAR-583: the pure evaluator takes the
    reassembled outputs as an explicit parameter, never the legacy column)."""
    return {r.id: r.outputs_json for r in runs}


# ---------------------------------------------------------------------------
# Pure heuristics
# ---------------------------------------------------------------------------


class TestComputeVariantDivergence:
    def test_identical_outputs_have_zero_divergence(self) -> None:
        out = {"answer": {"text": "same", "n": 3}}
        assert compute_variant_divergence([out, out]) == 0.0

    def test_canonical_serialization_ignores_key_order(self) -> None:
        assert compute_variant_divergence([{"a": 1, "b": 2}, {"b": 2, "a": 1}]) == 0.0

    def test_different_outputs_have_positive_divergence(self) -> None:
        d = compute_variant_divergence([{"answer": "alpha"}, {"answer": "completely-different-answer"}])
        assert d > DEFAULT_DIVERGENCE_THRESHOLD

    def test_less_than_two_outputs_is_zero(self) -> None:
        assert compute_variant_divergence([{"answer": "x"}]) == 0.0
        assert compute_variant_divergence([]) == 0.0


class TestComputeCheckDifferentiation:
    def test_identical_values_are_zero(self) -> None:
        assert compute_check_differentiation([0.9, 0.9, 0.9]) == 0.0

    def test_spread_values_are_positive(self) -> None:
        assert compute_check_differentiation([0.95, 0.6, 0.3]) > 0.0

    def test_pass_fail_spread_differentiates(self) -> None:
        # All-pass => no differentiation; mixed pass/fail => differentiation.
        assert compute_check_differentiation([1.0, 1.0, 1.0]) == 0.0
        assert compute_check_differentiation([1.0, 0.0, 1.0]) > 0.0

    def test_less_than_two_values_is_zero(self) -> None:
        assert compute_check_differentiation([0.5]) == 0.0
        assert compute_check_differentiation([]) == 0.0


# ---------------------------------------------------------------------------
# evaluate_coverage_gap — decision logic
# ---------------------------------------------------------------------------


class TestEvaluateCoverageGap:
    def _gap_data(self, *, scores: list[float]) -> tuple[list[Any], list[Any], dict[Any, str]]:
        check_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id="v-1", variant_name="variant-a", outputs={"answer": "alpha"}),
            _run(uuid.uuid4(), variant_id="v-2", variant_name="variant-b", outputs={"answer": "bravo"}),
            _run(uuid.uuid4(), variant_id="v-3", variant_name="variant-c", outputs={"answer": "charlie"}),
        ]
        checks = [_check(r.id, check_id, score=s) for r, s in zip(runs, scores, strict=True)]
        return runs, checks, _check_defs(check_id)

    def test_high_divergence_low_differentiation_gap(self) -> None:
        """Variants diverge but checks score them ~the same => gap => improve_checks."""
        runs, checks, names = self._gap_data(scores=[0.91, 0.92, 0.90])
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=names, min_runs=3)

        assert summary.status == "complete"
        assert summary.variant_divergence >= DEFAULT_DIVERGENCE_THRESHOLD
        assert len(summary.checks) == 1
        gap = summary.checks[0]
        assert gap.has_gap is True
        assert gap.recommended_action == "improve_checks"
        assert gap.check_score_spread < 0.05

    def test_high_divergence_high_differentiation_no_gap(self) -> None:
        """Checks clearly separate the variants => no gap => ok."""
        runs, checks, names = self._gap_data(scores=[0.95, 0.6, 0.3])
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=names, min_runs=3)

        assert summary.status == "complete"
        gap = summary.checks[0]
        assert gap.has_gap is False
        assert gap.recommended_action == "ok"

    def test_pass_flag_used_when_score_absent(self) -> None:
        """When score is null, the passed boolean drives differentiation."""
        check_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id="v-1", outputs={"a": 1}),
            _run(uuid.uuid4(), variant_id="v-2", outputs={"b": 2}),
            _run(uuid.uuid4(), variant_id="v-3", outputs={"c": 3}),
        ]
        checks = [
            _check(runs[0].id, check_id, passed=True),
            _check(runs[1].id, check_id, passed=False),
            _check(runs[2].id, check_id, passed=True),
        ]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        gap = summary.checks[0]
        # Mixed pass/fail across diverged variants => the check did discriminate.
        assert gap.recommended_action == "ok"

    def test_all_passed_with_diverged_variants_is_gap(self) -> None:
        """All variants pass with high output divergence => check can't tell them apart."""
        check_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id="v-1", outputs={"answer": "alpha"}),
            _run(uuid.uuid4(), variant_id="v-2", outputs={"answer": "bravo"}),
            _run(uuid.uuid4(), variant_id="v-3", outputs={"answer": "charlie"}),
        ]
        checks = [_check(r.id, check_id, passed=True) for r in runs]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        assert summary.checks[0].has_gap is True

    def test_below_min_runs_is_insufficient_data(self) -> None:
        check_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id="v-1", variant_name="variant-a", outputs={"answer": "alpha"}),
            _run(uuid.uuid4(), variant_id="v-2", variant_name="variant-b", outputs={"answer": "bravo"}),
        ]
        checks = [
            _check(runs[0].id, check_id, score=0.9),
            _check(runs[1].id, check_id, score=0.9),
        ]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        assert summary.status == "insufficient_data"
        assert not summary.checks
        assert summary.run_count == 2

    def test_only_terminal_runs_count(self) -> None:
        check_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id="v-1", outputs={"a": 1}, status="complete"),
            _run(uuid.uuid4(), variant_id="v-2", outputs={"b": 2}, status="complete"),
            _run(uuid.uuid4(), variant_id="v-3", outputs={"c": 3}, status="running"),
        ]
        checks = [
            _check(runs[0].id, check_id, score=0.9),
            _check(runs[1].id, check_id, score=0.9),
            _check(runs[2].id, check_id, score=0.9),
        ]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        # Only two terminal runs have check data => below min_runs => no signal.
        assert summary.status == "insufficient_data"

    def test_prove_the_fix_gap_requires_both_conditions(self) -> None:
        """A gap fires only when variants diverged AND checks did not differentiate.

        Removing the variant-divergence gate would falsely emit a gap for a
        non-divergent batch; removing the differentiation gate would falsely
        clear a real gap. Both assertions pin the two-sided condition.
        """
        check_id = uuid.uuid4()
        # Non-divergent batch (near-identical outputs) + spread scores: no gap.
        same_runs = [
            _run(uuid.uuid4(), variant_id="v-1", outputs={"answer": "same"}),
            _run(uuid.uuid4(), variant_id="v-2", outputs={"answer": "same"}),
            _run(uuid.uuid4(), variant_id="v-3", outputs={"answer": "same"}),
        ]
        same_checks = [_check(r.id, check_id, score=s) for r, s in zip(same_runs, [0.9, 0.6, 0.3], strict=True)]
        no_gap = evaluate_coverage_gap(
            same_runs,
            same_checks,
            outputs_by_run=_outputs_by_run(same_runs),
            check_names=_check_defs(check_id),
            min_runs=3,
        )
        assert no_gap.status == "complete"
        assert no_gap.variant_divergence == 0.0
        assert no_gap.checks[0].has_gap is False
        assert no_gap.checks[0].recommended_action == "ok"

        # Divergent batch + flat scores: gap.
        diff_runs = [
            _run(uuid.uuid4(), variant_id="v-1", outputs={"answer": "alpha"}),
            _run(uuid.uuid4(), variant_id="v-2", outputs={"answer": "bravo"}),
            _run(uuid.uuid4(), variant_id="v-3", outputs={"answer": "charlie"}),
        ]
        diff_checks = [_check(r.id, check_id, score=s) for r, s in zip(diff_runs, [0.9, 0.9, 0.9], strict=True)]
        gap = evaluate_coverage_gap(
            diff_runs,
            diff_checks,
            outputs_by_run=_outputs_by_run(diff_runs),
            check_names=_check_defs(check_id),
            min_runs=3,
        )
        assert gap.status == "complete"
        assert gap.checks[0].has_gap is True
        assert gap.checks[0].recommended_action == "improve_checks"

    def test_invalid_min_runs_rejected(self) -> None:
        with pytest.raises(ValueError, match="min_runs must be >= 1"):
            evaluate_coverage_gap([], [], outputs_by_run={}, min_runs=0)

    def test_prove_the_fix_single_sample_check_is_no_gap(self) -> None:
        """An check with a result on only ONE variant must never emit a gap (Major 1).

        ``min_runs`` gates the TOTAL data-point run count, not per-check samples.
        An check that saw a value on a single variant has no second sample to
        compare against — its differentiation is meaningless, so it is marked
        ``insufficient_data`` and never routes to ``improve_checks`` (a
        data-coverage artifact, not an check-quality deficiency). Without the fix
        it returned differentiation ``0.0`` and falsely emitted ``has_gap=True``.
        """
        check_id = uuid.uuid4()
        single_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id="v-1", outputs={"answer": "alpha"}),
            _run(uuid.uuid4(), variant_id="v-2", outputs={"answer": "bravo"}),
            _run(uuid.uuid4(), variant_id="v-3", outputs={"answer": "charlie"}),
        ]
        checks = [
            # ``check_id`` present on all three runs -> run_count passes min_runs.
            _check(runs[0].id, check_id, score=0.90),
            _check(runs[1].id, check_id, score=0.90),
            _check(runs[2].id, check_id, score=0.90),
            # ``single_id`` present on only ONE run -> insufficient-data check.
            _check(runs[0].id, single_id, score=0.90),
        ]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        assert summary.status == "complete"
        gaps_by_check = {str(g.check_id): g for g in summary.checks}
        single = gaps_by_check[str(single_id)]
        assert single.has_gap is False
        assert single.recommended_action == "ok"
        assert single.status == "insufficient_data"

    def test_prove_the_fix_weighted_legacy_runs_participate(self) -> None:
        """Weighted runs lacking a stable variant id still participate (Major 2).

        The weighted single-shot path freezes ``variant_name`` even when the
        variant carries no persisted ``id`` (legacy). ``_variant_key`` falls back
        to ``variant_name`` so these runs are NOT silently skipped — otherwise a
        weighted group reports ``no gap`` despite real divergence.
        """
        check_id = uuid.uuid4()
        runs = [
            _run(uuid.uuid4(), variant_id=None, variant_name="variant-a", outputs={"answer": "alpha"}),
            _run(uuid.uuid4(), variant_id=None, variant_name="variant-b", outputs={"answer": "bravo"}),
            _run(uuid.uuid4(), variant_id=None, variant_name="variant-c", outputs={"answer": "charlie"}),
        ]
        checks = [_check(r.id, check_id, score=0.90) for r in runs]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        assert summary.status == "complete"
        assert summary.variant_divergence >= DEFAULT_DIVERGENCE_THRESHOLD
        gap = summary.checks[0]
        assert gap.has_gap is True
        assert gap.recommended_action == "improve_checks"

    def test_prove_the_fix_differentiation_uses_one_value_per_variant(self) -> None:
        """Divergence and differentiation must measure the SAME population (Major 3).

        When one variant has multiple terminal runs, its score must count ONCE in
        the differentiation std (only that variant's representative run), not once
        per run. Otherwise within-variant run variance is misread as the check
        having "differentiated" and clears a real gap. Pinned: variant ``v-1``
        has two runs (0.90 / 0.10); per-variant values are ``[0.90, 0.90]`` ->
        std 0 -> a gap fires. The old per-run behaviour used
        ``[0.90, 0.10, 0.90]`` -> std ~0.38 -> falsely reported ``ok``.
        """
        check_id = uuid.uuid4()
        v1_rep = _run(uuid.uuid4(), variant_id="v-1", outputs={"answer": "alpha"})
        v1_second = _run(uuid.uuid4(), variant_id="v-1", outputs={"answer": "alpha-2"})
        v2 = _run(uuid.uuid4(), variant_id="v-2", outputs={"answer": "bravo"})
        runs = [v1_rep, v1_second, v2]
        checks = [
            _check(v1_rep.id, check_id, score=0.90),
            _check(v1_second.id, check_id, score=0.10),  # within-variant run variance
            _check(v2.id, check_id, score=0.90),
        ]
        summary = evaluate_coverage_gap(runs, checks, outputs_by_run=_outputs_by_run(runs), check_names=_check_defs(check_id), min_runs=3)
        assert summary.status == "complete"
        gap = summary.checks[0]
        # ONE value per variant: [0.90 (v-1 rep), 0.90 (v-2)] => std 0 => gap.
        # Asserted BEFORE ``status`` so a population-misalignment regression (the
        # old per-run std ~0.38 reporting "ok") is caught by the signal that
        # matters, not the new status field.
        assert gap.has_gap is True
        assert gap.recommended_action == "improve_checks"
        assert gap.status == "complete"
        assert summary.variant_divergence >= DEFAULT_DIVERGENCE_THRESHOLD


# --------------------------------------------------------------------------- #
# FAR-1729: source-table pin — the coverage-gap name lookup reads ``checks``  #
# --------------------------------------------------------------------------- #
class TestFar1729CheckNameLookupSourcePin:
    """``_load_check_names`` must query ``checks``, never the frozen table.

    ``check_definitions`` was frozen by the 0254 cutover (no production write
    path post-cutover); reading it cannot name any post-cutover result the
    gap report surfaces. The pin fails if the source is reverted.
    """

    async def test_name_lookup_compiles_against_checks_table(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from farna.core.check_engine.coverage_gap import _load_check_names

        captured: list[str] = []

        def _execute(stmt, params=None):
            captured.append(str(stmt))
            result = MagicMock()
            result.all = MagicMock(return_value=[])
            return result

        session = AsyncMock()
        session.execute = AsyncMock(side_effect=_execute)

        names = await _load_check_names(session, org_id=uuid.uuid4(), check_ids={uuid.uuid4()})
        assert names == {}

        stale = [s for s in captured if "check_definitions" in s]
        assert not stale, f"_load_check_names must not read the frozen table: {stale}"
        assert any("FROM checks" in s for s in captured), f"no checks read captured: {captured}"
