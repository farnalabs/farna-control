"""FAR-3198 — the check-gate decision vocabulary is CLOSED at its boundary.

The check gate decides with a strict equality
(``failure_behaviour == "block"``, ``pipeline_engine/check_persist_order.py:500``;
mirrored at ``check_engine/__init__.py:366``). A value that is neither ``warn``
nor ``block`` would fall through to "continue" — i.e. fail OPEN. The gate is
safe only because that vocabulary is closed at the typed DTO boundary
(``FailureBehaviour = Literal["warn", "block"]``) AND at every policy-gate
creation path (the allowlist). This pins the two closures to each other so a
future widening on one side cannot silently outrun the other, which would make
the exhaustive decision table in
``tests/unit/core/check_engine/test_guardrail_check_decision_table.py`` cover a
space that no longer matches the reachable input.
"""

from typing import get_args

from farna.core.check_engine import FailureBehaviour
from farna.db.crud.pipeline import _POLICY_GATE_ACTIONS


def test_failure_behaviour_vocabulary_matches_the_creation_allowlist() -> None:
    literal = set(get_args(FailureBehaviour))
    allowlist = set(_POLICY_GATE_ACTIONS)
    assert literal == allowlist, (
        "FailureBehaviour and the policy-gate creation allowlist have diverged: "
        f"Literal={sorted(literal)} allowlist={sorted(allowlist)}. "
        "The check gate decides by equality with 'block', so every value the "
        "Literal admits must also be creatable (and vice versa). If this changed "
        "on purpose, update the decision table in "
        "tests/unit/core/check_engine/test_guardrail_check_decision_table.py too."
    )
