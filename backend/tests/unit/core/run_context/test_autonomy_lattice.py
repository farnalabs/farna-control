"""Exhaustive proof that autonomy gating never exceeds the pipeline ceiling (FAR-3199).

The autonomy lattice is three levels, ordered by ``autonomy_level_rank`` (as the
code defines it, not lexicographically):

    manual_approval (0) < notify_on_complete (1) < fully_autonomous (2)

Earned autonomy is proved here over the WHOLE finite lattice, never by sampling.
The properties the product sells (ADR 062 / ``docs/autonomy-study.md``):

1. ``resolve_autonomy`` never returns an effective level above the resolved
   ceiling, for every combination of pipeline default, ceiling, pinned-at-start
   earned level, live earned level, recommendation and gating flag.
2. A demotion (live < pinned) bites an in-flight run at its next gate.
3. A promotion (live > pinned) never loosens an in-flight run; it applies only
   to runs created after approval (they pin the promoted level at start).
4. An unknown / null / malformed value fails closed: it is treated exactly as an
   absent value, never as the most autonomous level.
5. ONE ordering (``autonomy_level_rank``) is used by the resolver's ceiling
   clamp, the write-time ceiling validator, and BOTH manual promotion surfaces
   (REST + MCP). Two orderings would be a finding; none exists.
6. A manual promotion above the ceiling is REFUSED (422 / ``validation_failed``),
   never silently clamped. A context-setter *recommendation* above the ceiling
   is a different, lower-trust path: it is clamped (to the earned base when gating
   is on and a live earned level exists, else to the ceiling) and the clamp
   drives the audited ``run.autonomy_recommendation_clamped`` event. Both are
   pinned.

The level set is declared as DATA (``LATTICE``) so adding a level to
``AutonomyLevel`` without extending the table fails
``test_declared_lattice_is_the_real_level_set`` rather than silently widening
the proof's blind spot.
"""

from __future__ import annotations

import itertools
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from farna.api.mcp_tools.pipelines import _mcp_autonomy_direction_error
from farna.api.routes.pipelines import _assert_autonomy_change_direction
from farna.core.pipeline_engine.executor_parts.run_shape import _clamp_to_ceiling
from farna.core.pipeline_engine.node_runner import (
    _emit_autonomy_clamp_event,
    _hitl_review_autonomy_result,
)
from farna.core.run_context.autonomy import (
    AUTONOMY_LEVEL_VALUES,
    PIPELINE_EARNED_AT_START_KEY,
    PIPELINE_MAX_AUTONOMY_KEY,
    AutonomyLevel,
    AutonomyResolution,
    _min_level,
    autonomy_level_rank,
    resolve_autonomy,
    validate_autonomy_ceiling,
)

# The lattice, declared as DATA in ascending autonomy order (never read from the
# enum) so an added level fails the level-set test below until this table is
# extended and every exhaustive sweep grows with it.
LATTICE: tuple[AutonomyLevel, ...] = (
    AutonomyLevel.MANUAL_APPROVAL,
    AutonomyLevel.NOTIFY_ON_COMPLETE,
    AutonomyLevel.FULLY_AUTONOMOUS,
)

_MANUAL = AutonomyLevel.MANUAL_APPROVAL
_NOTIFY = AutonomyLevel.NOTIFY_ON_COMPLETE
_FULLY = AutonomyLevel.FULLY_AUTONOMOUS

#: Every value a lattice slot can take, including the null (absent) case.
_LATTICE_VALUES: tuple[str | None, ...] = (None, *[level.value for level in LATTICE])

#: Spellings the enum must refuse. Deliberately excludes ``None`` (the absent
#: case is proved separately) and case variants (``_missing_`` matches those
#: case-insensitively by design; canonicalisation is enforced at the write
#: boundary, not here).
_UNPARSEABLE_TOKENS: tuple[Any, ...] = ("", "bogus", "notify-complete", " fully_autonomous", "fully_autonomous ", 42, 3.5, object())


def _parsed(raw: Any) -> AutonomyLevel | None:
    """Independent mirror of ``_try_autonomy``: None for absent/unparseable."""
    if raw is None:
        return None
    try:
        return AutonomyLevel(raw)
    except ValueError:
        return None


def _lower(levels: list[AutonomyLevel]) -> AutonomyLevel:
    """Rank-lowest of ``levels`` - the oracle's min, computed independently."""
    return min(levels, key=autonomy_level_rank)


def _oracle(
    default_raw: Any,
    ceiling_raw: Any,
    start_raw: Any,
    live_raw: Any,
    rec_raw: Any,
    *,
    gating: bool,
) -> tuple[AutonomyLevel, AutonomyLevel, AutonomyLevel | None]:
    """An independent specification of ``resolve_autonomy`` (rank-based min)."""
    default_level = _parsed(default_raw)
    ceiling = _parsed(ceiling_raw) or default_level or _MANUAL
    base_default = default_level or _MANUAL
    if gating:
        earned = [level for level in (_parsed(start_raw), _parsed(live_raw)) if level is not None]
        base_source = _lower(earned) if earned else base_default
    else:
        base_source = base_default
    base = _lower([base_source, ceiling])
    rec = _parsed(rec_raw)
    if rec is None:
        effective = base
    elif autonomy_level_rank(rec) <= autonomy_level_rank(base):
        effective = rec
    elif gating and _parsed(live_raw) is not None:
        effective = base
    else:
        effective = _lower([rec, ceiling])
    return effective, ceiling, rec


def _resolve(default_raw: Any, ceiling_raw: Any, start_raw: Any, live_raw: Any, rec_raw: Any, *, gating: bool) -> AutonomyResolution:
    """Drive the REAL resolver with one lattice point seeded into run_context."""
    return resolve_autonomy(
        default_raw,
        {
            PIPELINE_MAX_AUTONOMY_KEY: ceiling_raw,
            PIPELINE_EARNED_AT_START_KEY: start_raw,
            "autonomy_recommendation": rec_raw,
        },
        earned_live=live_raw,
        gating_enabled=gating,
    )


def _ceiling_validation_accepts(default: AutonomyLevel, ceiling: AutonomyLevel | None) -> bool:
    """True when ``validate_autonomy_ceiling`` accepts the (default, ceiling) pair."""
    try:
        validate_autonomy_ceiling(default.value, None if ceiling is None else ceiling.value)
    except ValueError:
        return False
    return True


def _rest_promote_allowed(current: AutonomyLevel, target: AutonomyLevel, ceiling: AutonomyLevel) -> bool:
    """True when the REST promotion direction check accepts the change."""
    try:
        _assert_autonomy_change_direction(target_level=target, current_level=current, ceiling=ceiling, promote=True)
    except HTTPException:
        return False
    return True


def _rest_demote_allowed(current: AutonomyLevel, target: AutonomyLevel, ceiling: AutonomyLevel) -> bool:
    """True when the REST demotion direction check accepts the change."""
    try:
        _assert_autonomy_change_direction(target_level=target, current_level=current, ceiling=ceiling, promote=False)
    except HTTPException:
        return False
    return True


# ---------------------------------------------------------------------------
# The lattice and its ordering
# ---------------------------------------------------------------------------


def test_declared_lattice_is_the_real_level_set() -> None:
    """Adding a level without extending ``LATTICE`` (and so the sweeps) fails."""
    assert tuple(AutonomyLevel) == LATTICE
    assert [level.value for level in LATTICE] == AUTONOMY_LEVEL_VALUES
    # Ranks are total, distinct and contiguous 0..n-1 (a total order).
    assert [autonomy_level_rank(level) for level in LATTICE] == list(range(len(LATTICE)))


def test_ordering_is_total_and_antisymmetric() -> None:
    """For any pair exactly one of lower/equal/higher holds; the order flips."""
    for a, b in itertools.product(LATTICE, repeat=2):
        rank_a = autonomy_level_rank(a)
        rank_b = autonomy_level_rank(b)
        assert sum([rank_a < rank_b, rank_a == rank_b, rank_a > rank_b]) == 1
        assert (rank_a < rank_b) == (rank_b > rank_a)
        assert (rank_a == rank_b) == (rank_b == rank_a)


def test_ordering_is_transitive() -> None:
    for a, b, c in itertools.product(LATTICE, repeat=3):
        rank_a = autonomy_level_rank(a)
        rank_b = autonomy_level_rank(b)
        rank_c = autonomy_level_rank(c)
        if rank_a <= rank_b <= rank_c:
            assert rank_a <= rank_c


def test_one_ordering_drives_the_ceiling_check_and_both_promotion_surfaces() -> None:
    """The clamp, the write-time validator and both promotion checks agree.

    ``"fully_autonomous"`` sorts BEFORE ``"manual_approval"`` lexicographically,
    so a second (string) ordering would pick the opposite level here. The
    rank-based clamp/validator/Direction checks must all choose the rank order.
    """
    for lower, higher in itertools.combinations(LATTICE, 2):
        assert _min_level(higher, lower) == lower
        assert _min_level(lower, higher) == lower
        assert _clamp_to_ceiling(higher, lower.value) == lower.value
        assert _clamp_to_ceiling(lower, higher.value) == lower.value
        assert _ceiling_validation_accepts(lower, higher)
        assert not _ceiling_validation_accepts(higher, lower)
        assert _rest_promote_allowed(lower, higher, higher)
        assert not _rest_promote_allowed(lower, higher, lower)
        assert _mcp_autonomy_direction_error(True, higher, lower, higher) is None
        assert _mcp_autonomy_direction_error(True, higher, lower, lower) is not None


def test_ceiling_validator_accepts_exactly_ceiling_at_or_above_default() -> None:
    for default, ceiling in itertools.product(LATTICE, repeat=2):
        expected = autonomy_level_rank(ceiling) >= autonomy_level_rank(default)
        assert _ceiling_validation_accepts(default, ceiling) == expected
    for default in LATTICE:
        # A NULL ceiling imposes no violation - resolution falls back to the default.
        assert _ceiling_validation_accepts(default, None)


# ---------------------------------------------------------------------------
# Property 1: a run never executes above the pipeline ceiling
# ---------------------------------------------------------------------------


def test_effective_never_exceeds_the_ceiling_over_the_whole_lattice() -> None:
    """Property 1 + the clamp flag, exhaustively over every level combination."""
    for default_raw, ceiling_raw, start_raw, live_raw, rec_raw in itertools.product(_LATTICE_VALUES, repeat=5):
        for gating in (False, True):
            resolution = _resolve(default_raw, ceiling_raw, start_raw, live_raw, rec_raw, gating=gating)
            expected_effective, expected_ceiling, expected_requested = _oracle(default_raw, ceiling_raw, start_raw, live_raw, rec_raw, gating=gating)
            assert autonomy_level_rank(resolution.effective) <= autonomy_level_rank(resolution.ceiling)
            assert resolution.effective == expected_effective
            assert resolution.ceiling == expected_ceiling
            assert resolution.requested == expected_requested
            assert resolution.clamped == (expected_requested is not None and expected_effective != expected_requested)


def test_in_flight_resolution_is_the_minimum_of_pin_live_and_ceiling() -> None:
    """The general in-flight rule: ``min(pinned-at-start, live, ceiling)``."""
    for default_raw, ceiling_raw, start_raw, live_raw in itertools.product(_LATTICE_VALUES, repeat=4):
        resolution = _resolve(default_raw, ceiling_raw, start_raw, live_raw, None, gating=True)
        earned = [level for level in (_parsed(start_raw), _parsed(live_raw)) if level is not None]
        base_source = _lower(earned) if earned else (_parsed(default_raw) or _MANUAL)
        expected = _lower([base_source, _parsed(ceiling_raw) or _parsed(default_raw) or _MANUAL])
        assert resolution.effective == expected


# ---------------------------------------------------------------------------
# Property 2: demotion bites an in-flight run at its next gate
# ---------------------------------------------------------------------------


def test_demotion_bites_an_in_flight_run_at_its_next_gate() -> None:
    for low, high in itertools.combinations(LATTICE, 2):
        resolution = resolve_autonomy(
            high.value,
            {PIPELINE_EARNED_AT_START_KEY: high.value, PIPELINE_MAX_AUTONOMY_KEY: high.value},
            earned_live=low.value,
            gating_enabled=True,
        )
        assert resolution.effective == low


def test_gating_off_ignores_the_earned_level_by_design() -> None:
    """With the flag OFF the earned level is not read (S0 byte-identical path)."""
    for default, start, live in itertools.product(LATTICE, repeat=3):
        resolution = resolve_autonomy(
            default.value,
            {PIPELINE_EARNED_AT_START_KEY: start.value},
            earned_live=live.value,
            gating_enabled=False,
        )
        assert resolution.effective == default


# ---------------------------------------------------------------------------
# Property 3: promotion never reaches a run that has already started
# ---------------------------------------------------------------------------


def test_promotion_never_reaches_an_in_flight_run() -> None:
    for low, high in itertools.combinations(LATTICE, 2):
        resolution = resolve_autonomy(
            high.value,
            {PIPELINE_EARNED_AT_START_KEY: low.value, PIPELINE_MAX_AUTONOMY_KEY: high.value},
            earned_live=high.value,
            gating_enabled=True,
        )
        # The live (promoted) level is higher, but the pinned-at-start level wins.
        assert resolution.effective == low


# ---------------------------------------------------------------------------
# Property 4: unknown / null / malformed fails closed
# ---------------------------------------------------------------------------

#: (slot index, baseline) where the slot's VALID value changes the resolution,
#: so the fail-closed equality below is not vacuous.
_FAIL_CLOSED_CASES: tuple[tuple[int, tuple[Any, ...]], ...] = (
    (0, (_FULLY.value, None, None, None, None)),
    (1, (_MANUAL.value, _FULLY.value, None, None, _FULLY.value)),
    (2, (_MANUAL.value, _FULLY.value, _FULLY.value, None, None)),
    (3, (_MANUAL.value, _FULLY.value, None, _FULLY.value, None)),
    (4, (_MANUAL.value, _FULLY.value, None, None, _FULLY.value)),
)


def test_unparseable_values_fail_closed_to_the_absent_resolution() -> None:
    """Garbage in a slot behaves exactly as if the slot were absent (never FULLY)."""
    for slot, baseline in _FAIL_CLOSED_CASES:
        absent = list(baseline)
        absent[slot] = None
        expected = _resolve(*absent, gating=True)
        with_valid = _resolve(*baseline, gating=True)
        # Non-vacuity: the valid value in this slot actually moves the result.
        assert with_valid != expected
        for token in _UNPARSEABLE_TOKENS:
            mutated = list(baseline)
            mutated[slot] = token
            assert _resolve(*mutated, gating=True) == expected


def test_the_enum_refuses_unknown_spellings() -> None:
    for token in _UNPARSEABLE_TOKENS:
        with pytest.raises(ValueError, match="Invalid autonomy level"):
            AutonomyLevel(token)


def test_everything_absent_resolves_to_manual_approval() -> None:
    """The empty lattice point resolves to the SAFEST level, never the most autonomous."""
    resolution = resolve_autonomy(None, None)
    assert resolution.effective == _MANUAL
    assert resolution.ceiling == _MANUAL
    assert resolution.requested is None
    assert not resolution.clamped
    all_garbage = _resolve("bogus", "bogus", "bogus", "bogus", "bogus", gating=True)
    assert all_garbage.effective == _MANUAL
    assert all_garbage.ceiling == _MANUAL


# ---------------------------------------------------------------------------
# Property 6: a manual promotion above the ceiling is REFUSED, not clamped
# ---------------------------------------------------------------------------


def test_manual_promotion_above_the_ceiling_is_refused_never_clamped() -> None:
    """REST and MCP promote iff ``current < target <= ceiling``; else refuse 422."""
    for current, target, ceiling in itertools.product(LATTICE, repeat=3):
        must_allow = autonomy_level_rank(current) < autonomy_level_rank(target) <= autonomy_level_rank(ceiling)
        assert _rest_promote_allowed(current, target, ceiling) == must_allow
        assert (_mcp_autonomy_direction_error(True, target, current, ceiling) is None) == must_allow
        if must_allow:
            # A granted promotion is applied in full - it is not silently clamped.
            assert autonomy_level_rank(target) <= autonomy_level_rank(ceiling)
            continue
        with pytest.raises(HTTPException) as exc_info:
            _assert_autonomy_change_direction(target_level=target, current_level=current, ceiling=ceiling, promote=True)
        assert exc_info.value.status_code == 422
        if autonomy_level_rank(target) > autonomy_level_rank(current):
            # The only remaining refusal reason is the ceiling.
            assert "ceiling" in exc_info.value.detail


def test_manual_demotion_is_always_allowed_and_never_ceiling_blocked() -> None:
    """Lowering autonomy adds human review: it is safe at ANY ceiling."""
    for current, target, ceiling in itertools.product(LATTICE, repeat=3):
        must_allow = autonomy_level_rank(target) < autonomy_level_rank(current)
        assert _rest_demote_allowed(current, target, ceiling) == must_allow
        assert (_mcp_autonomy_direction_error(False, target, current, ceiling) is None) == must_allow


def test_recommendation_above_the_ceiling_is_held_at_the_earned_base_and_flagged_for_the_audit() -> None:
    """The lower-trust context-setter path IS clamped, and only then flagged."""
    for default, ceiling, rec in itertools.product(LATTICE, repeat=3):
        if autonomy_level_rank(rec) <= autonomy_level_rank(ceiling):
            continue
        resolution = resolve_autonomy(
            default.value,
            {PIPELINE_MAX_AUTONOMY_KEY: ceiling.value, "autonomy_recommendation": rec.value},
            earned_live=default.value,
            gating_enabled=True,
        )
        assert resolution.effective == min(default, ceiling, key=autonomy_level_rank)
        assert resolution.requested == rec
        assert resolution.clamped
        assert resolution.capped_at_earned


async def test_a_clamped_recommendation_emits_the_audit_event_and_a_granted_one_does_not() -> None:
    """The ``clamped`` flag is exactly what drives the clamp audit emission."""
    emitter = AsyncMock()
    with patch("farna.core.pipeline_engine.node_hitl.emit_autonomy_clamp_telemetry", new=emitter):
        granted = AutonomyResolution(effective=_NOTIFY, requested=_NOTIFY, ceiling=_FULLY, clamped=False)
        await _emit_autonomy_clamp_event(session_factory=None, org_id=None, run_id=None, pipeline_id=None, review_id="gate", resolution=granted)
        assert emitter.await_count == 0
        clamped = AutonomyResolution(effective=_NOTIFY, requested=_FULLY, ceiling=_NOTIFY, clamped=True)
        await _emit_autonomy_clamp_event(session_factory=None, org_id=None, run_id=None, pipeline_id=None, review_id="gate", resolution=clamped)
        assert emitter.await_count == 1
        kwargs = emitter.await_args_list[-1].kwargs
        assert kwargs["requested"] == _FULLY.value
        assert kwargs["effective"] == _NOTIFY.value
        assert kwargs["ceiling"] == _NOTIFY.value


# ---------------------------------------------------------------------------
# The real gate call site resolves the same ceiling-clamped level
# ---------------------------------------------------------------------------


def test_hitl_gate_applies_the_same_ceiling_clamped_level() -> None:
    """``_hitl_review_autonomy_result`` uses the proven resolution, not a copy."""
    for default, ceiling, pin, live in itertools.product(LATTICE, repeat=4):
        state = {
            "run_context": {
                "_pipeline_default_autonomy": default.value,
                PIPELINE_MAX_AUTONOMY_KEY: ceiling.value,
                PIPELINE_EARNED_AT_START_KEY: pin.value,
            }
        }
        resolution, artifact = _hitl_review_autonomy_result("gate", state, False, earned_live=live.value, gating_enabled=True)
        expected, expected_ceiling, _requested = _oracle(default.value, ceiling.value, pin.value, live.value, None, gating=True)
        assert resolution.effective == expected
        assert resolution.ceiling == expected_ceiling
        if resolution.effective == _FULLY:
            assert artifact is not None
            assert artifact["artifacts"][0]["status"] == "skipped"
        elif resolution.effective == _NOTIFY:
            assert artifact is not None
            assert artifact["artifacts"][0]["status"] == "auto_approved"
        else:
            assert artifact is None


def test_human_only_gate_never_acts_on_autonomy_at_any_level() -> None:
    """A human_only gate always interrupts, regardless of the resolved level."""
    for level in LATTICE:
        state = {"run_context": {"_pipeline_default_autonomy": level.value}}
        resolution, artifact = _hitl_review_autonomy_result("gate", state, True, earned_live=level.value, gating_enabled=True)
        assert resolution.effective == level
        assert artifact is None
