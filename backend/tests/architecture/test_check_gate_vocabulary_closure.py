"""FAR-3198 — the check-gate decision vocabulary is CLOSED at its boundary.

The check gate decides with strict equality (``failure_behaviour == "block"``,
``failure_behaviour == "escalate"``) and every other failure behaviour continues.
A value outside the handled set would fall through to "continue" — i.e. fail
OPEN. The gate is safe only because that vocabulary is closed at the typed DTO
boundary (``FailureBehaviour = Literal["warn", "block"]``) AND at every
policy-gate creation path (the allowlist). This pins the two closures to each
other so a future widening on one side cannot silently outrun the other.

FAR-1694 S5: the policy-gate creation allowlist also admits ``escalate`` (a
ROUTING TRANSITION, deliberately NOT a check ``FailureBehaviour`` — the ticket
keeps it out of the eval behaviour vocabulary). The check gate handles it
explicitly (``PolicyGateEscalationRequired``) and the decision table pins it,
so the extra allowlist value is not an unhandled fall-through.
"""

from typing import get_args

from farna.core.check_engine import FailureBehaviour
from farna.db.crud.pipeline import _POLICY_GATE_ACTIONS


def test_failure_behaviour_vocabulary_matches_the_creation_allowlist() -> None:
    literal = set(get_args(FailureBehaviour))
    allowlist = set(_POLICY_GATE_ACTIONS)
    assert literal <= allowlist, f"FailureBehaviour and the policy-gate creation allowlist have diverged: Literal={sorted(literal)} allowlist={sorted(allowlist)}. Every FailureBehaviour the check gate admits must also be creatable as a policy-gate action."
    assert allowlist - literal == {"escalate"}, "Only 'escalate' may be a policy-gate action outside FailureBehaviour; it is handled explicitly as a routing transition (FAR-1694 S5) and pinned in tests/unit/core/check_engine/test_guardrail_check_decision_table.py."
