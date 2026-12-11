"""Exhaustive security properties of the offline-verifiable evidence pack (FAR-3117).

These tests establish the pack's tamper-evidence, canonicalisation stability and
verifier totality as properties over input *classes*, not by example. They run in
the normal unit suite (no DB, no Docker, no network) so they gate every PR.

Three property groups:

1. **Tamper evidence, both scopes** — a single-field mutation of any exported event
   must change at least one of the three quantities the signed manifest pins:
   ``event_count``, ``head_hash`` or ``gaps``. The ``run`` scope re-anchors across
   interleaved events, so the quantity that catches a mutation differs by position
   and by whether the run's events are contiguous in the org chain.

   KNOWN LIMITATION (established mechanically, reported on FAR-3117): on a
   ``run``-scoped chain whose *second* included event already re-anchors on a
   foreign predecessor (a gap at index 1), mutating the *first* event changes none
   of the three quantities. The mutation is still rejected end-to-end because the
   signed ``audit-events.ndjson`` file digest no longer matches — see
   ``test_known_limitation_first_event_mutation_in_gapped_run_chain``.

2. **Canonicalisation stability** — every representation a value can take on its
   journey (exporter in-memory -> ndjson file -> verifier-decoded) either produces
   the same bytes or the difference is a distinct, injective digest. The signer and
   the verifier take the same byte path *by construction* (same function objects).

3. **Verifier totality** — ``verify_evidence_pack`` never raises on a malformed or
   hostile artefact; it returns ``valid=False`` and reports the failing check in
   ``errors``.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

import farna.core.audit_logger as audit_logger_pkg
import farna.core.evidence_pack.build as build_mod
import farna.core.evidence_pack.chain as chain_mod
import farna.core.evidence_pack.signing as signing_mod
import farna.core.evidence_pack.verify as verify_mod
from farna.core.audit_logger import hashing as hashing_mod
from farna.core.audit_logger.hashing import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    build_evidence_pack,
    verify_evidence_pack,
)
from farna.core.evidence_pack.canonical import (
    canonical_json_bytes as canonical_mod_bytes,
)
from farna.core.evidence_pack.canonical import decode_ndjson, encode_ndjson
from farna.core.evidence_pack.chain import recompute_chain

ORG = "00000000-0000-0000-0000-0000000000aa"
OTHER_ORG = "00000000-0000-0000-0000-0000000000bb"
CREATED_AT = "2026-12-10T12:00:00+00:00"

#: Every per-event field that feeds the chain hash or the linkage. ``organisation_id``
#: is NOT an exported per-event field (``_audit_event_to_dict`` never emits one and
#: ``_event_hash`` ignores a per-event value); it is the recompute-level org argument,
#: exercised separately by ``test_wrong_organisation_id_changes_the_head``.
EVENT_FIELDS = (
    "event_type",
    "actor_user_id",
    "resource_type",
    "resource_id",
    "payload_json",
    "request_id",
    "id",
    "created_at",
)
LINKAGE_FIELDS = (*EVENT_FIELDS, "previous_hash")


# ---------------------------------------------------------------------------
# Helpers: build correctly-linked event chains in the export-dict shape
# ---------------------------------------------------------------------------


def _raw_event(index: int, previous_hash: str | None) -> dict[str, Any]:
    """One exported event dict, with the given ``previous_hash`` (no hash computed)."""
    return {
        "id": f"00000000-0000-0000-0000-{index:012d}",
        "event_type": f"event.{index}",
        "actor_user_id": None,
        "resource_type": "run",
        "resource_id": None,
        "payload_json": {"n": index},
        "request_id": None,
        "previous_hash": previous_hash,
        "created_at": f"2026-01-01T00:00:{index:02d}+00:00",
    }


def _hash_event(event: dict[str, Any], previous_hash: str | None, org: str = ORG) -> str:
    return compute_event_hash(
        event["event_type"],
        event["actor_user_id"],
        event["resource_type"],
        event["resource_id"],
        event["payload_json"],
        event["request_id"],
        previous_hash,
        event["id"],
        org,
        event["created_at"],
    )


def _linked_events(count: int = 3, org: str = ORG) -> list[dict[str, Any]]:
    """A gapless, correctly-linked chain — the shape a valid org-scoped pack carries."""
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index in range(count):
        event = _raw_event(index, previous)
        previous = _hash_event(event, previous, org)
        events.append(event)
    return events


def _gapped_run_chain() -> list[dict[str, Any]]:
    """A 3-event run chain whose second event re-anchors on a foreign predecessor.

    ``e0`` anchors at a foreign predecessor, ``e1`` anchors at a *different* foreign
    predecessor (so recomputing crosses a gap at index 1), and ``e2`` links
    contiguously to ``e1``. This is exactly the interleaved-event shape the run scope
    is designed to tolerate.
    """
    e0 = _raw_event(0, "a" * 64)
    e1 = _raw_event(1, "b" * 64)
    h1 = _hash_event(e1, "b" * 64)
    e2 = _raw_event(2, h1)
    return [e0, e1, e2]


def _mutate(events: list[dict[str, Any]], pos: int, field: str) -> list[dict[str, Any]]:
    """Return a copy of *events* with a single field of ``events[pos]`` changed."""
    mutated = [dict(event) for event in events]
    target = dict(events[pos])
    if field == "payload_json":
        target[field] = {"tampered": True}
    elif field == "previous_hash":
        target[field] = "d" * 64
    elif field in ("actor_user_id", "resource_id"):
        target[field] = "00000000-0000-0000-0000-0000000000ff"
    elif field == "id":
        target[field] = "00000000-0000-0000-0000-0000000000fe"
    elif field == "created_at":
        target[field] = "2030-01-01T00:00:00+00:00"
    elif field == "request_id":
        target[field] = "tampered-request"
    elif field == "event_type":
        target[field] = "event.tampered"
    elif field == "resource_type":
        target[field] = "resource.tampered"
    else:  # pragma: no cover - guards the test helper itself
        raise AssertionError(f"unknown field {field!r}")
    mutated[pos] = target
    return mutated


def _quantity_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """True when a pinned quantity (event_count / head_hash / gaps) changed."""
    changed = before["event_count"] != after["event_count"] or before["head_hash"] != after["head_hash"] or before["gaps"] != after["gaps"]
    return bool(changed)


def _build_chain(kind: str) -> list[dict[str, Any]]:
    if kind == "contiguous":
        return _linked_events(3)
    if kind == "gapped":
        return _gapped_run_chain()
    raise AssertionError(f"unknown chain kind {kind!r}")


# ---------------------------------------------------------------------------
# Property group 1: tamper evidence, both scopes
# ---------------------------------------------------------------------------


class TestOrgScopeTamperEvidence:
    """Org scope is a strict gapless linked list: every mutation changes the head."""

    @pytest.mark.parametrize("pos", [0, 1, 2])
    @pytest.mark.parametrize("field", LINKAGE_FIELDS, ids=list(LINKAGE_FIELDS))
    def test_single_field_mutation_changes_a_pinned_quantity(self, pos: int, field: str) -> None:
        base = _linked_events(3)
        before = recompute_chain(base, ORG, scope="org")
        assert before["valid"] is True

        mutated = _mutate(base, pos, field)
        after = recompute_chain(mutated, ORG, scope="org")

        assert _quantity_changed(before, after)

    def test_reorder_is_caught(self) -> None:
        base = _linked_events(3)
        before = recompute_chain(base, ORG, scope="org")

        reordered = [base[1], base[0], base[2]]
        after = recompute_chain(reordered, ORG, scope="org")

        assert _quantity_changed(before, after)

    def test_removal_is_caught(self) -> None:
        base = _linked_events(3)
        before = recompute_chain(base, ORG, scope="org")

        after = recompute_chain([base[0], base[2]], ORG, scope="org")

        assert _quantity_changed(before, after)

    def test_addition_is_caught(self) -> None:
        base = _linked_events(3)
        before = recompute_chain(base, ORG, scope="org")

        foreign = _raw_event(7, "c" * 64)
        after = recompute_chain([base[0], foreign, base[1], base[2]], ORG, scope="org")

        assert _quantity_changed(before, after)


class TestRunScopeTamperEvidence:
    """Run scope re-anchors across interleaved events; the catching quantity varies."""

    @pytest.mark.parametrize("pos", [0, 1, 2])
    @pytest.mark.parametrize("field", LINKAGE_FIELDS, ids=list(LINKAGE_FIELDS))
    def test_contiguous_chain_single_field_mutation_is_caught(self, pos: int, field: str) -> None:
        base = _linked_events(3)
        before = recompute_chain(base, ORG, scope="run")
        assert before["gaps"] == 0

        mutated = _mutate(base, pos, field)
        after = recompute_chain(mutated, ORG, scope="run")

        assert _quantity_changed(before, after)

    @pytest.mark.parametrize("pos", [1, 2])
    @pytest.mark.parametrize("field", LINKAGE_FIELDS, ids=list(LINKAGE_FIELDS))
    def test_gapped_chain_non_first_event_mutation_is_caught(self, pos: int, field: str) -> None:
        """On a gapped run chain, mutating any non-first event still changes a quantity.

        The middle event is caught by ``gaps`` (the re-anchor point moves); the last
        event is caught by ``head_hash``.
        """
        base = _gapped_run_chain()
        before = recompute_chain(base, ORG, scope="run")
        assert before["gaps"] == 1

        mutated = _mutate(base, pos, field)
        after = recompute_chain(mutated, ORG, scope="run")

        assert _quantity_changed(before, after)

    @pytest.mark.parametrize("kind", ["contiguous", "gapped"], ids=["contiguous", "gapped"])
    def test_reorder_is_caught(self, kind: str) -> None:
        base = _build_chain(kind)
        before = recompute_chain(base, ORG, scope="run")

        after = recompute_chain([base[1], base[0], base[2]], ORG, scope="run")

        assert _quantity_changed(before, after)

    @pytest.mark.parametrize("kind", ["contiguous", "gapped"], ids=["contiguous", "gapped"])
    def test_removal_is_caught(self, kind: str) -> None:
        base = _build_chain(kind)
        before = recompute_chain(base, ORG, scope="run")

        after = recompute_chain([base[0], base[2]], ORG, scope="run")

        assert _quantity_changed(before, after)

    @pytest.mark.parametrize("kind", ["contiguous", "gapped"], ids=["contiguous", "gapped"])
    def test_addition_is_caught(self, kind: str) -> None:
        base = _build_chain(kind)
        before = recompute_chain(base, ORG, scope="run")

        foreign = _raw_event(7, "c" * 64)
        after = recompute_chain([base[0], foreign, base[1], base[2]], ORG, scope="run")

        assert _quantity_changed(before, after)

    def test_known_limitation_first_event_mutation_in_gapped_run_chain(self) -> None:
        """KNOWN LIMITATION pinned by FAR-3117, not an accepted-security claim.

        On a run-scoped chain whose second event already re-anchors on a foreign
        predecessor (gap at index 1), the first event's hash is only ever compared
        against that already-unequal predecessor, so changing the first event does not
        move ``event_count``/``head_hash``/``gaps``. A third party tampering with the
        first event is still rejected end-to-end because the signed
        ``audit-events.ndjson`` file digest no longer matches; this test pins BOTH
        facts so a future hardening of the chain (which would start catching it) fails
        this test and must be reflected here.
        """
        base = _gapped_run_chain()
        before = recompute_chain(base, ORG, scope="run")

        for field in LINKAGE_FIELDS:
            mutated = _mutate(base, 0, field)
            after = recompute_chain(mutated, ORG, scope="run")
            assert after["event_count"] == before["event_count"]
            assert after["head_hash"] == before["head_hash"]
            assert after["gaps"] == before["gaps"]

        # The pack-level backstop: mutating the events file bytes fails the signed
        # file digest, so the whole pack is still rejected.
        private_pem, public_pem = generate_keypair()
        pack = build_evidence_pack(
            organisation_id=ORG,
            events=base,
            run_ids=["run-1"],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            scope="run",
        )
        tampered = _mutate(base, 0, "event_type")
        pack["files"][AUDIT_EVENTS_FILE] = {"content_b64": base64.b64encode(encode_ndjson(tampered)).decode("ascii")}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is False
        assert result.files_ok is False
        assert result.errors

    @pytest.mark.parametrize("scope", ["org", "run"], ids=["org", "run"])
    def test_wrong_organisation_id_changes_the_head(self, scope: str) -> None:
        """The recompute-level ``organisation_id`` is a hash input on both scopes."""
        base = _linked_events(3)
        original = recompute_chain(base, ORG, scope=scope)
        wrong = recompute_chain(base, OTHER_ORG, scope=scope)

        assert wrong["head_hash"] != original["head_hash"]


# ---------------------------------------------------------------------------
# Property group 2: canonicalisation stability
# ---------------------------------------------------------------------------


class TestCanonicalRepresentation:
    """Distinct representations are distinct, and the event path round-trips stably."""

    def test_int_and_float_render_differently(self) -> None:
        assert canonical_mod_bytes({"x": 1}) != canonical_mod_bytes({"x": 1.0})

    def test_bool_and_int_render_differently(self) -> None:
        assert canonical_mod_bytes({"x": True}) != canonical_mod_bytes({"x": 1})

    def test_bool_and_float_render_differently(self) -> None:
        assert canonical_mod_bytes({"x": True}) != canonical_mod_bytes({"x": 1.0})

    def test_string_and_int_render_differently(self) -> None:
        assert canonical_mod_bytes({"x": "1"}) != canonical_mod_bytes({"x": 1})

    def test_float_exponent_form_renders_deterministically(self) -> None:
        # 1e5 is the float 100000.0, so json renders it as "100000.0" (not "1e5").
        assert canonical_mod_bytes({"x": 1e5}) == b'{"x":100000.0}'

    def test_non_ascii_is_literal_utf8_not_escaped(self) -> None:
        encoded = canonical_mod_bytes({"x": "caf\u00e9"})

        assert "café".encode() in encoded
        assert b"\\u00e9" not in encoded

    def test_nfc_and_nfd_are_distinct_bytes(self) -> None:
        # The canonical form does NOT Unicode-normalise: two visually identical
        # strings in different normal forms hash differently (injective, not lossy).
        nfc = canonical_mod_bytes({"x": "caf\u00e9"})
        nfd = canonical_mod_bytes({"x": "cafe\u0301"})

        assert nfc != nfd

    def test_key_order_does_not_change_the_bytes(self) -> None:
        assert canonical_mod_bytes({"b": 2, "a": 1}) == canonical_mod_bytes({"a": 1, "b": 2})

    def test_nesting_key_order_does_not_change_the_bytes(self) -> None:
        first = {"outer": {"z": 1, "a": [3, {"y": 2, "b": 1}]}}
        second = {"outer": {"a": [3, {"b": 1, "y": 2}], "z": 1}}

        assert canonical_mod_bytes(first) == canonical_mod_bytes(second)

    def test_none_absent_and_empty_string_are_distinct(self) -> None:
        none_bytes = canonical_mod_bytes({"x": None})
        absent_bytes = canonical_mod_bytes({})
        empty_str_bytes = canonical_mod_bytes({"x": ""})

        assert none_bytes != absent_bytes
        assert none_bytes != empty_str_bytes
        assert absent_bytes != empty_str_bytes

    def test_empty_containers_are_distinct_from_absent(self) -> None:
        assert canonical_mod_bytes({"x": {}}) != canonical_mod_bytes({})
        assert canonical_mod_bytes({"x": []}) != canonical_mod_bytes({})

    def test_manifest_canonicaliser_rejects_decimal(self) -> None:
        # canonical_json_bytes (the manifest serialiser) has no ``default=str``;
        # the manifest never carries a Decimal, so this is fail-loud, not a hazard.
        with pytest.raises(TypeError):
            canonical_mod_bytes({"x": Decimal("1.5")})

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"v": 1}, id="int"),
            pytest.param({"v": 1.0}, id="float"),
            pytest.param({"v": 1e20}, id="float-exponent"),
            pytest.param({"v": True}, id="bool"),
            pytest.param({"v": Decimal("1.5")}, id="decimal"),
            pytest.param({"v": "hello"}, id="str"),
            pytest.param({"v": None}, id="none"),
            pytest.param({"v": {}}, id="empty-dict"),
            pytest.param({"v": []}, id="empty-list"),
            pytest.param({"v": {"a": [1, 2.5, "x", None, True], "b": {"c": {"d": []}}}}, id="nested-mixed"),
            pytest.param({"v": "caf\u00e9"}, id="nfc"),
            pytest.param({"v": "cafe\u0301"}, id="nfd"),
            pytest.param({"v": 10**30}, id="large-int"),
        ],
    )
    def test_payload_round_trips_through_the_chain_hash(self, payload: dict[str, Any]) -> None:
        """Every payload representation hashes identically after the ndjson round-trip.

        The exporter hashes the in-memory event; the verifier hashes the decoded
        event. For the signed chain to verify, ``compute_event_hash`` must agree on
        both — this proves the round-trip is hash-preserving for each representation.
        """
        events = [_raw_event(0, None)]
        events[0]["payload_json"] = payload

        decoded = decode_ndjson(encode_ndjson(events))

        assert _hash_event(events[0], None) == _hash_event(decoded[0], None)

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"v": 1}, id="int"),
            pytest.param({"v": 1.0}, id="float"),
            pytest.param({"v": Decimal("1.5")}, id="decimal"),
            pytest.param({"v": "cafe\u0301"}, id="nfd"),
            pytest.param({"v": {"a": [1, "x", None]}}, id="nested-mixed"),
        ],
    )
    def test_pack_with_representation_verifies_end_to_end(self, payload: dict[str, Any]) -> None:
        private_pem, public_pem = generate_keypair()
        events = [_raw_event(0, None)]
        events[0]["payload_json"] = payload

        pack = build_evidence_pack(
            organisation_id=ORG,
            events=events,
            run_ids=[],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            scope="run",
        )
        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is True
        assert not result.errors


class TestSameBytePathByConstruction:
    """The exporter/verifier share the ONE serialiser and ONE hash — by identity.

    These identity assertions fail the moment a second implementation is introduced
    anywhere on the sign or verify path, turning a "should be the same" convention
    into a structural guarantee.
    """

    def test_chain_and_verifier_share_recompute_chain(self) -> None:
        assert verify_mod.__dict__["recompute_chain"] is chain_mod.recompute_chain
        assert build_mod.__dict__["recompute_chain"] is chain_mod.recompute_chain

    def test_chain_uses_the_one_hash_implementation(self) -> None:
        assert chain_mod.__dict__["compute_event_hash"] is hashing_mod.compute_event_hash
        assert audit_logger_pkg.compute_event_hash is hashing_mod.compute_event_hash

    def test_verifier_and_signer_share_the_one_canonicaliser(self) -> None:
        assert verify_mod.__dict__["canonical_json_bytes"] is canonical_mod_bytes
        assert signing_mod.__dict__["canonical_json_bytes"] is canonical_mod_bytes

    def test_exporter_uses_the_one_ndjson_encoder(self) -> None:
        assert build_mod.__dict__["encode_ndjson"] is encode_ndjson

    def test_verifier_rederives_the_signed_chain_from_the_decoded_events(self) -> None:
        """The chain the verifier recomputes is over the DECODED file bytes."""
        private_pem, _ = generate_keypair()
        events = _linked_events(3)
        pack = build_evidence_pack(
            organisation_id=ORG,
            events=events,
            run_ids=[],
            exporter_identity="test-suite",
            created_at=CREATED_AT,
            private_key_pem=private_pem,
            scope="run",
        )

        decoded = decode_ndjson(base64.b64decode(pack["files"][AUDIT_EVENTS_FILE]["content_b64"]))
        rederived = recompute_chain(decoded, ORG, scope="run")

        for field in ("event_count", "head_hash", "gaps", "valid", "scope"):
            assert rederived[field] == pack["manifest"]["audit_chain"][field]


# ---------------------------------------------------------------------------
# Property group 3: verifier totality on hostile artefacts
# ---------------------------------------------------------------------------


def _valid_pack() -> tuple[dict[str, Any], str]:
    private_pem, public_pem = generate_keypair()
    pack = build_evidence_pack(
        organisation_id=ORG,
        events=_linked_events(2),
        extra_files={"notes.txt": b"hello"},
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        scope="run",
    )
    return pack, public_pem


def _drop_section(name: str) -> Callable[[dict[str, Any]], None]:
    def mutate(pack: dict[str, Any]) -> None:
        del pack[name]

    return mutate


def _set_manifest_field(name: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def mutate(pack: dict[str, Any]) -> None:
        pack["manifest"][name] = value

    return mutate


class TestVerifierTotality:
    """``verify_evidence_pack`` never raises; hostile input is ``valid=False``."""

    @pytest.mark.parametrize(
        "mutator",
        [
            pytest.param(_drop_section("manifest"), id="missing-manifest"),
            pytest.param(_drop_section("signature"), id="missing-signature"),
            pytest.param(_drop_section("files"), id="missing-files"),
            pytest.param(lambda pack: pack.__setitem__("manifest", 7), id="manifest-not-mapping"),
            pytest.param(lambda pack: pack.__setitem__("signature", 7), id="signature-not-mapping"),
            pytest.param(lambda pack: pack.__setitem__("files", 7), id="files-not-mapping"),
            pytest.param(_set_manifest_field("files", "not-a-list"), id="files-not-a-list"),
            pytest.param(_set_manifest_field("audit_chain", "not-an-object"), id="chain-not-an-object"),
            pytest.param(
                lambda pack: pack["signature"].__setitem__("algorithm", "rsa"),
                id="non-ed25519-algorithm",
            ),
            pytest.param(
                lambda pack: pack["signature"].__setitem__("value", ""),
                id="signature-empty-value",
            ),
            pytest.param(
                lambda pack: pack["signature"].__setitem__("value", 123),
                id="signature-non-string-value",
            ),
            pytest.param(
                lambda pack: pack["files"][AUDIT_EVENTS_FILE].__setitem__("content_b64", "!!!not base64!!!"),
                id="invalid-base64-content",
            ),
            pytest.param(
                lambda pack: pack["files"].__setitem__("smuggled.txt", {"content_b64": "aGVsbG8="}),
                id="extra-unlisted-file",
            ),
            pytest.param(
                lambda pack: pack["files"].pop(AUDIT_EVENTS_FILE),
                id="manifest-names-a-missing-file",
            ),
        ],
    )
    def test_hostile_mutation_does_not_raise_and_is_invalid(self, mutator: Callable[[dict[str, Any]], None]) -> None:
        pack, public_pem = _valid_pack()
        mutator(pack)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.errors

    def test_empty_pack_reports_a_missing_section_error(self) -> None:
        _, public_pem = _valid_pack()

        result = verify_evidence_pack({}, public_key_pem=public_pem)

        assert result.valid is False
        assert result.manifest_ok is False
        assert result.errors

    def test_manifest_that_cannot_be_canonicalised_is_reported(self) -> None:
        pack, public_pem = _valid_pack()
        # A set is not JSON-serialisable, so canonical_json_bytes raises; the verifier
        # must convert that into an authorship failure, not propagate it.
        pack["manifest"]["organisation_id"] = {1, 2, 3}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.authorship_ok is False
        assert any("canonicalised" in message for message in result.errors)

    def test_deeply_nested_manifest_value_does_not_raise(self) -> None:
        pack, public_pem = _valid_pack()
        nested: Any = "x"
        for _ in range(100):
            nested = [nested]
        pack["manifest"]["extra_nested"] = nested

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.errors

    def test_oversized_string_value_does_not_raise(self) -> None:
        pack, public_pem = _valid_pack()
        pack["manifest"]["exporter_identity"] = "A" * 100_000

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.errors

    def test_valid_pack_still_verifies(self) -> None:
        """Control case: the fuzz mutations above are the only reason the others fail."""
        pack, public_pem = _valid_pack()

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is True
        assert not result.errors
