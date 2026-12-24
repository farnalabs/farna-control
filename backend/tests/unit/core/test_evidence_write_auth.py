"""Producer write-authorisation tests (FAR-966 chunk 7, spec criteria W1-W3).

Covers the key-namespace ownership map (``KEY_NAMESPACE_OWNERSHIP``) via
``assert_write_authorisation``:

- **W1** — a producer writing a key within its namespace is accepted.
- **W2** — a producer writing a key outside its namespace raises
  ``EvidenceWriteAuthorisationError`` (at least 3 cross-namespace cases,
  parametrised).
- **W3** — a producer with an unrecognised type raises
  ``EvidenceWriteAuthorisationError``.

Also asserts the map's coherence invariants: every producer type in the map
must be a member of the authoritative DB CHECK vocabulary
(``PRODUCER_TYPES``).
"""

import pytest

from farna.core.check_engine.evidence_layer import (
    KEY_NAMESPACE_OWNERSHIP,
    EvidenceWriteAuthorisationError,
    assert_write_authorisation,
)
from farna.db.models.evidence import PRODUCER_TYPES

# ---------------------------------------------------------------------------
# W1 — authorised write accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("producer_type", "key"),
    [
        ("check", "check_passed"),
        ("check", "check_score"),
        ("system_state", "connector_health"),
        ("system_state", "sandbox_region"),
        ("system_state", "capability_reasoning"),
        ("run", "node_has_work"),
        ("run", "ticket_to_pr_pull_request_evidence"),
        ("derived", "changed_set_evaluated"),
    ],
    ids=[
        "check-passed",
        "check-score",
        "system-state-connector",
        "system-state-sandbox",
        "system-state-capability",
        "run-node",
        "run-ticket-to-pr",
        "derived-changed-set",
    ],
)
def test_w1_authorised_write_accepted(producer_type: str, key: str) -> None:
    """A producer writing a key within its own namespace is accepted (no raise)."""
    assert_write_authorisation(producer_type, key)  # does not raise


def test_w1_every_registered_prefix_is_accepted_for_its_owner() -> None:
    """Every prefix registered in the map accepts its own prefix verbatim
    (never an empty, or wrongly-cased, prefix set)."""
    accepted_pairs: list[tuple[str, str]] = []
    for producer_type, prefixes in KEY_NAMESPACE_OWNERSHIP.items():
        for prefix in prefixes:
            assert_write_authorisation(producer_type, prefix)
            accepted_pairs.append((producer_type, prefix))
    assert accepted_pairs
    assert ("check", "check_") in accepted_pairs
    assert ("run", "node_") in accepted_pairs


# ---------------------------------------------------------------------------
# W2 — unauthorised write rejected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("producer_type", "key"),
    [
        ("run", "check_passed"),
        ("run", "connector_health"),
        ("check", "node_has_work"),
        ("system_state", "check_passed"),
        ("system_state", "node_has_work"),
        ("policy_gate", "check_passed"),
        ("derived", "node_has_work"),
    ],
)
def test_w2_unauthorised_write_rejected(producer_type: str, key: str) -> None:
    """A producer writing outside its namespace raises EvidenceWriteAuthorisationError."""
    with pytest.raises(EvidenceWriteAuthorisationError) as excinfo:
        assert_write_authorisation(producer_type, key)
    message = str(excinfo.value)
    assert "not authorised to write key" in message
    # The offending producer type and key appear so operators can diagnose.
    assert producer_type in message
    assert key in message


def test_w2_boundary_exact_key_without_suffix_is_rejected() -> None:
    """Prefix ownership matches the prefix, not any string starting with the
    producer name: ``check`` alone does not start with ``check_`` and must be
    rejected for the ``check`` producer."""
    with pytest.raises(EvidenceWriteAuthorisationError):
        assert_write_authorisation("check", "check")


def test_w2_derived_namespace_owns_changed_set_prefix_only() -> None:
    """``derived`` owns the ``changed_set_`` prefix (FAR-1691) and nothing
    else: any other key is unauthorised. ``policy_gate`` — opened to the
    ``gate_`` prefix by FAR-939 chunk 12 (CO-6) — is asserted by
    ``test_w2_policy_gate_namespace_opened_to_the_gate_prefix_only``; its
    positive case is covered by ``test_w1_every_registered_prefix_is_accepted_for_its_owner``.
    """
    assert KEY_NAMESPACE_OWNERSHIP["derived"] == {"changed_set_"}
    with pytest.raises(EvidenceWriteAuthorisationError):
        assert_write_authorisation("derived", "check_passed")


def test_w2_policy_gate_namespace_opened_to_the_gate_prefix_only() -> None:
    """FAR-939 chunk 12 (CO-6): ``policy_gate`` was opened — but ONLY to the
    ``gate_`` prefix, for the human-decision grounding rows (§3.4 key
    ``gate_decision_<policy_gate_id>``, shipped with the opening). Any other
    key for this producer is still unauthorised."""
    assert KEY_NAMESPACE_OWNERSHIP["policy_gate"] == {"gate_"}
    with pytest.raises(EvidenceWriteAuthorisationError):
        assert_write_authorisation("policy_gate", "check_passed")


# ---------------------------------------------------------------------------
# W3 — unknown producer type rejected
# ---------------------------------------------------------------------------


def test_w3_unknown_producer_type_rejected() -> None:
    """A producer type outside the map raises even for an empty key."""
    with pytest.raises(EvidenceWriteAuthorisationError) as excinfo:
        assert_write_authorisation("intruder", "check_passed")
    assert "Unknown producer type: intruder" in str(excinfo.value)


@pytest.mark.parametrize("producer_type", ["", "CHECK", "check2", "run_", None])
def test_w3_unknown_producer_type_rejected_parametrised(producer_type: object) -> None:
    """Case variations, suffixes, empty and None are all unknown producer types."""
    with pytest.raises(EvidenceWriteAuthorisationError, match="Unknown producer type"):
        assert_write_authorisation(producer_type, "check_passed")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Map coherence invariants
# ---------------------------------------------------------------------------


def test_map_producer_types_are_subset_of_check_vocabulary() -> None:
    """Every producer type in KEY_NAMESPACE_OWNERSHIP must be a member of the
    authoritative DB CHECK constraint vocabulary (PRODUCER_TYPES)."""
    map_types = frozenset(KEY_NAMESPACE_OWNERSHIP.keys())
    assert map_types.issubset(PRODUCER_TYPES)
    assert map_types == PRODUCER_TYPES


def test_map_prefixes_follow_producer_type_namespace() -> None:
    """Each registered key prefix begins with its producer's own namespace stem
    (check -> check_, run -> node_ etc.), keeping cross-producer confusion out."""
    assert KEY_NAMESPACE_OWNERSHIP["check"] == {"check_"}
    assert KEY_NAMESPACE_OWNERSHIP["run"] == {"node_", "ticket_to_pr_"}
    assert KEY_NAMESPACE_OWNERSHIP["system_state"] == {
        "connector_",
        "sandbox_",
        "capability_",
    }
