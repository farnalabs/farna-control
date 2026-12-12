"""Tests: bounded retention and the signed truncation descriptor (FAR-3161).

A run-scoped evidence pack is capped, and a long run's NEWEST events carry its
terminal HITL gate decisions. Retention therefore keeps the newest events and
retains terminal decisions ahead of filler (subject to the cap: the newest
pinned decisions are kept if they alone exceed it), and the signed manifest
states what was dropped plus the anchor the retained segment verifies from.
These tests pin both the retention policy in isolation and its effect on an
offline-verified pack.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    build_evidence_pack,
    encode_ndjson,
    sha256_hex,
    sign_manifest,
    verify_evidence_pack,
)
from farna.core.evidence_pack.truncation import (
    DROPPED_END_MIXED,
    DROPPED_END_OLDEST,
    TERMINAL_DECISION_EVENT_TYPES,
    EventRetainer,
)
from farna.core.evidence_pack.verify import OUTCOME_TAMPERED, OUTCOME_UNCHECKED

ORG = "00000000-0000-0000-0000-0000000000aa"
RUN = "00000000-0000-0000-0000-0000000000bb"
CREATED_AT = "2026-12-10T12:00:00+00:00"
DECISION = "hitl.gate_decided"


def _linked_events(event_types: list[str]) -> list[dict[str, Any]]:
    """A correctly hash-linked run-scoped event sequence in export dict shape."""
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index, event_type in enumerate(event_types, start=1):
        event_id = f"evt-{index:03d}"
        created_at = f"2026-01-01T00:00:{index:02d}+00:00"
        payload: dict[str, Any] = {"seq": index}
        previous_hash = previous
        previous = compute_event_hash(event_type, None, "run", RUN, payload, None, previous_hash, event_id, ORG, created_at)
        events.append(
            {
                "id": event_id,
                "event_type": event_type,
                "actor_user_id": None,
                "resource_type": "run",
                "resource_id": RUN,
                "payload_json": payload,
                "request_id": None,
                "previous_hash": previous_hash,
                "created_at": created_at,
            }
        )
    return events


def _retain(event_types: list[str], *, max_events: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    retainer = EventRetainer(max_events=max_events)
    for event in _linked_events(event_types):
        retainer.add(event)
    return retainer.finish()


def _ids(events: list[dict[str, Any]]) -> list[str]:
    return [str(event.get("id")) for event in events]


def _keypair() -> tuple[str, str]:
    return generate_keypair()


def _build_truncated_pack(private_pem: str) -> dict[str, Any]:
    retained, descriptor = _retain(["run.started", DECISION, "run.node", "run.node", "run.completed"], max_events=3)
    assert descriptor is not None
    return build_evidence_pack(
        organisation_id=ORG,
        events=retained,
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        truncated=True,
        truncation=descriptor,
        scope="run",
    )


def _re_sign(pack: dict[str, Any], private_pem: str) -> dict[str, Any]:
    pack["signature"] = sign_manifest(pack["manifest"], private_pem)
    return pack


def _replace_events_file(pack: dict[str, Any], content: bytes) -> None:
    """Swap the bundle's events file and keep the signed manifest's digest honest."""
    pack["files"][AUDIT_EVENTS_FILE] = {"content_b64": base64.b64encode(content).decode("ascii")}
    for entry in pack["manifest"]["files"]:
        if entry["path"] == AUDIT_EVENTS_FILE:
            entry["sha256"] = sha256_hex(content)
            entry["size"] = len(content)


class TestEventRetainer:
    def test_under_the_cap_is_unchanged(self) -> None:
        events = _linked_events(["run.started", "run.completed", "run.completed"])

        retainer = EventRetainer(max_events=5)
        for event in events:
            retainer.add(event)
        retained, descriptor = retainer.finish()

        assert retained == events
        assert descriptor is None

    def test_keeps_the_newest_events_when_over_the_cap(self) -> None:
        retained, descriptor = _retain(["a", "b", "c", "d", "e"], max_events=3)

        assert _ids(retained) == ["evt-003", "evt-004", "evt-005"]
        assert descriptor is not None
        assert descriptor["dropped_end"] == DROPPED_END_OLDEST
        assert descriptor["dropped_event_count"] == 2
        assert descriptor["retained_event_count"] == 3
        assert descriptor["total_event_count"] == 5
        assert descriptor["pinned_event_count"] == 0
        assert not descriptor["pinned_event_types"]
        # The anchor names the first retained event and the predecessor hash its
        # run-scoped chain walk re-anchors on.
        assert descriptor["first_retained_id"] == "evt-003"
        assert descriptor["first_retained_previous_hash"] == retained[0]["previous_hash"]

    def test_retains_a_terminal_decision_older_than_the_window(self) -> None:
        retained, descriptor = _retain(["run.started", DECISION, "f1", "f2", "f3"], max_events=3)

        # Newest three are evt-003..005; the pinned decision (evt-002) takes the
        # fourth slot so the window keeps only its newest two.
        assert _ids(retained) == ["evt-002", "evt-004", "evt-005"]
        assert retained[0]["event_type"] == DECISION
        assert descriptor is not None
        assert descriptor["dropped_event_count"] == 2
        assert descriptor["retained_event_count"] == 3
        assert descriptor["pinned_event_count"] == 1
        assert descriptor["pinned_event_types"] == [DECISION]

    def test_pinned_decisions_take_priority_when_they_fill_the_cap(self) -> None:
        retained, descriptor = _retain([DECISION, DECISION, "f1", "f2", "f3"], max_events=2)

        # Both older decisions are pinned outside the newest-two window, and they
        # win the whole cap: no filler survives.
        assert _ids(retained) == ["evt-001", "evt-002"]
        assert descriptor is not None
        assert descriptor["pinned_event_count"] == 2
        assert descriptor["dropped_event_count"] == 3

    def test_a_decision_inside_the_window_is_not_counted_as_pinned(self) -> None:
        retained, descriptor = _retain(["f0", DECISION, "f2"], max_events=2)

        assert _ids(retained) == ["evt-002", "evt-003"]
        assert descriptor is not None
        assert descriptor["pinned_event_count"] == 0
        assert not descriptor["pinned_event_types"]

    def test_pinned_overflow_keeps_the_newest_decisions(self) -> None:
        retained, descriptor = _retain([DECISION, DECISION], max_events=1)

        assert _ids(retained) == ["evt-002"]
        assert descriptor is not None
        assert descriptor["dropped_event_count"] == 1
        # A clean oldest-prefix drop: the newest event is retained and the older
        # one is dropped, even though both are pinned decisions.
        assert descriptor["dropped_end"] == DROPPED_END_OLDEST

    def test_pinned_over_the_cap_keeps_the_newest_and_drops_older_pinned(self) -> None:
        retained, descriptor = _retain([DECISION, DECISION, DECISION], max_events=2)

        # Three terminal decisions over a cap of two: the newest two survive and
        # the oldest pinned one is dropped — the cap is never exceeded.
        assert _ids(retained) == ["evt-002", "evt-003"]
        assert descriptor is not None
        assert descriptor["retained_event_count"] == 2
        assert descriptor["dropped_event_count"] == 1
        assert descriptor["dropped_end"] == DROPPED_END_OLDEST

    def test_a_newer_decision_is_not_evicted_by_an_older_pinned_one(self) -> None:
        # The FAR-3161 bug: [DEC, f1, DEC, f2] at cap 2 kept the OLDER decision
        # and dropped the NEWER one because the pinned events were budgeted
        # against the same window. Both decisions must survive; only filler goes.
        retained, descriptor = _retain([DECISION, "f1", DECISION, "f2"], max_events=2)

        assert _ids(retained) == ["evt-001", "evt-003"]
        assert [event["event_type"] for event in retained] == [DECISION, DECISION]
        assert descriptor is not None
        assert descriptor["retained_event_count"] == 2
        assert descriptor["dropped_event_count"] == 2
        # Kept the older pinned decision while dropping a younger filler, so the
        # drop is NOT a contiguous oldest prefix and must not be labelled so.
        assert descriptor["dropped_end"] == DROPPED_END_MIXED

    def test_the_newest_interleaved_decision_survives_the_cap(self) -> None:
        # [DEC, f1, f2, DEC, f3, f4] at cap 3: keep both pinned decisions plus
        # the single newest unpinned event (evt-006). The NEWER decision (evt-004)
        # is retained, not dropped in favour of the older one.
        retained, descriptor = _retain([DECISION, "f1", "f2", DECISION, "f3", "f4"], max_events=3)

        assert _ids(retained) == ["evt-001", "evt-004", "evt-006"]
        assert [event["id"] for event in retained if event["event_type"] == DECISION] == ["evt-001", "evt-004"]
        assert descriptor is not None
        # Only evt-001 sits outside the three-newest window; the newer decision
        # (evt-004) is inside it, so it is not counted as an out-of-suffix pin.
        assert descriptor["pinned_event_count"] == 1
        assert descriptor["dropped_event_count"] == 3
        assert descriptor["dropped_end"] == DROPPED_END_MIXED

    def test_a_pinned_event_without_an_id_is_keyed_by_its_position(self) -> None:
        # Exercises the ``_pin_key`` ``event_id is None`` arm: an id-less pinned
        # event is still keyed (by stream position) and still retained.
        events = _linked_events([DECISION, "f1", "f2"])
        events[0]["id"] = None

        retainer = EventRetainer(max_events=2)
        for event in events:
            retainer.add(event)
        retained, descriptor = retainer.finish()

        assert [event["event_type"] for event in retained] == [DECISION, "f2"]
        assert descriptor is not None
        assert descriptor["pinned_event_count"] == 1
        assert descriptor["dropped_end"] == DROPPED_END_MIXED

    def test_max_events_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="max_events must be at least 1"):
            EventRetainer(max_events=0)

    def test_the_decision_vocabulary_is_the_hitl_terminal_decision(self) -> None:
        assert DECISION in TERMINAL_DECISION_EVENT_TYPES


class TestSignedTruncationDescriptor:
    def test_a_truncated_run_pack_verifies_offline_and_states_the_anchor(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)

        manifest = pack["manifest"]
        assert manifest["audit_chain"]["truncated"] is True
        assert manifest["audit_chain"]["event_count"] == 3
        # The pinned decision (evt-002) sits ahead of a dropped younger filler
        # (evt-003), so the drop is mixed, not a clean oldest prefix.
        assert manifest["truncation"]["dropped_end"] == DROPPED_END_MIXED
        assert manifest["truncation"]["retained_event_count"] == 3
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True, result.errors
        assert result.chain_ok is True

    def test_a_truncated_pack_that_keeps_the_genesis_event_verifies(self) -> None:
        # The retained set is the run's first event (previous_hash null), so the
        # descriptor's anchor is legitimately null — the ``anchor is None`` side
        # of the verifier's shape check. The drop is mixed: the newer filler was
        # dropped while the older pinned genesis decision was kept.
        private_pem, public_pem = _keypair()
        retained, descriptor = _retain([DECISION, "f1"], max_events=1)
        assert _ids(retained) == ["evt-001"]
        assert descriptor is not None
        assert descriptor["dropped_end"] == DROPPED_END_MIXED
        assert descriptor["first_retained_previous_hash"] is None

        pack = build_evidence_pack(
            organisation_id=ORG,
            events=retained,
            run_ids=["run-1"],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            truncated=True,
            truncation=descriptor,
            scope="run",
        )

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is True, result.errors

    def test_an_oldest_drop_that_retains_the_genesis_event_is_rejected(self) -> None:
        # A clean oldest-prefix drop necessarily dropped the run's genesis event,
        # so a null first_retained_previous_hash contradicts dropped_end="oldest".
        private_pem, public_pem = _keypair()
        events = _linked_events([DECISION, "f1"])

        pack = build_evidence_pack(
            organisation_id=ORG,
            events=events[:1],
            run_ids=["run-1"],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            truncated=True,
            truncation={
                "dropped_end": DROPPED_END_OLDEST,
                "dropped_event_count": 1,
                "retained_event_count": 1,
                "total_event_count": 2,
                "first_retained_id": "evt-001",
                "first_retained_previous_hash": None,
                "pinned_event_count": 0,
            },
            scope="run",
        )

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert any("oldest-prefix drop" in error for error in result.errors)

    def test_an_under_cap_pack_carries_no_truncation_descriptor(self) -> None:
        private_pem, public_pem = _keypair()
        events = _linked_events(["run.started", "run.completed"])

        pack = build_evidence_pack(
            organisation_id=ORG,
            events=events,
            run_ids=["run-1"],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            scope="run",
        )

        assert "truncation" not in pack["manifest"]
        assert pack["manifest"]["audit_chain"]["truncated"] is False
        assert verify_evidence_pack(pack, public_key_pem=public_pem).valid is True

    def test_a_descriptor_without_truncation_is_rejected_at_build(self) -> None:
        private_pem, _ = _keypair()

        with pytest.raises(ValueError, match="truncated and truncation must be set together"):
            build_evidence_pack(
                organisation_id=ORG,
                events=_linked_events(["run.started"]),
                exporter_identity="test-suite",
                created_at=CREATED_AT,
                private_key_pem=private_pem,
                truncation={
                    "dropped_end": DROPPED_END_OLDEST,
                    "dropped_event_count": 1,
                    "retained_event_count": 1,
                    "total_event_count": 2,
                    "first_retained_id": "evt-002",
                    "first_retained_previous_hash": None,
                    "pinned_event_count": 0,
                },
            )

    def test_truncation_without_a_descriptor_is_rejected_at_verify(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        del pack["manifest"]["truncation"]
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.manifest_ok is False
        assert result.outcome == OUTCOME_UNCHECKED
        assert any("no 'truncation' descriptor" in error for error in result.errors)

    def test_a_descriptor_on_an_untruncated_chain_is_rejected(self) -> None:
        private_pem, public_pem = _keypair()
        events = _linked_events(["run.started", "run.completed"])
        pack = build_evidence_pack(
            organisation_id=ORG,
            events=events,
            run_ids=["run-1"],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            scope="run",
        )
        pack["manifest"]["truncation"] = {
            "dropped_end": DROPPED_END_OLDEST,
            "dropped_event_count": 1,
            "retained_event_count": 2,
            "total_event_count": 3,
            "first_retained_id": "evt-001",
            "first_retained_previous_hash": None,
            "pinned_event_count": 0,
        }
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert any("its audit chain is not truncated" in error for error in result.errors)

    def test_a_non_mapping_descriptor_is_rejected(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        manifest: dict[str, Any] = pack["manifest"]
        manifest["truncation"] = "dropped some events"
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert any("'truncation' must be an object" in error for error in result.errors)

    def test_an_empty_events_file_with_a_descriptor_is_tampered_not_a_crash(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        empty = encode_ndjson([])
        _replace_events_file(pack, empty)
        chain = pack["manifest"]["audit_chain"]
        chain["event_count"] = 0
        chain["head_hash"] = None
        chain["gaps"] = 0
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.outcome == OUTCOME_TAMPERED
        assert any("does not match the events file" in error for error in result.errors)

    @pytest.mark.parametrize(
        ("mutate", "expected_error"),
        [
            (lambda d: d.update(dropped_end="newest"), "dropped_end' must be 'oldest'"),
            (lambda d: d.update(dropped_event_count="2"), "counts must be non-negative integers"),
            (lambda d: d.update(dropped_event_count=True), "counts must be non-negative integers"),
            (lambda d: d.update(dropped_event_count=0, total_event_count=3), "dropped_event_count' must be at least 1"),
            (lambda d: d.update(retained_event_count=0, total_event_count=2), "retained_event_count' must be at least 1"),
            (lambda d: d.update(total_event_count=99), "counts do not reconcile"),
            (lambda d: d.update(pinned_event_count=4), "pinned_event_count' exceeds the retained event count"),
            (lambda d: d.update(first_retained_id=None), "first_retained_id' must name the first retained event"),
            (lambda d: d.update(first_retained_previous_hash=123), "first_retained_previous_hash' must be a string or null"),
            (lambda d: d.pop("pinned_event_count"), "'truncation' is missing 'pinned_event_count'"),
        ],
        ids=[
            "wrong-dropped-end",
            "non-integer-count",
            "boolean-count",
            "zero-dropped",
            "zero-retained",
            "unreconciled-total",
            "pinned-exceeds-retained",
            "missing-first-id",
            "non-string-anchor",
            "missing-field",
        ],
    )
    def test_malformed_descriptor_values_are_rejected(self, mutate: Any, expected_error: str) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        mutate(pack["manifest"]["truncation"])
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert any(expected_error in error for error in result.errors)

    def test_a_descriptor_count_that_disagrees_with_the_events_is_tampered(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        pack["manifest"]["truncation"]["retained_event_count"] = 2
        pack["manifest"]["truncation"]["total_event_count"] = 4
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.outcome == OUTCOME_TAMPERED
        assert any("does not match the events file" in error for error in result.errors)

    def test_a_first_id_that_does_not_name_the_first_event_is_tampered(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        pack["manifest"]["truncation"]["first_retained_id"] = "evt-999"
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_TAMPERED
        assert any("does not name the first exported event" in error for error in result.errors)

    def test_a_first_predecessor_that_disagrees_is_tampered(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build_truncated_pack(private_pem)
        pack["manifest"]["truncation"]["first_retained_previous_hash"] = "not-the-recorded-predecessor"
        _re_sign(pack, private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_TAMPERED
        assert any("first exported event's predecessor" in error for error in result.errors)
