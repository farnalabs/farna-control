"""Pre-signing redaction for the signed evidence pack.

A single-run evidence pack is normally complete: every event payload byte and
the whole run record travel inside the signed artefact. An operator who wants to
hand a pack to a wider audience — rather than to an auditor cleared for the raw
output — can opt in to a REDACTED pack (``GET .../evidence-pack?redact=true``).

Redaction happens BEFORE signing, and the chain is re-derived over the REDACTED
events. That is deliberate: the builder and the offline verifier both run the
same :func:`farna.core.evidence_pack.chain.recompute_chain` over the same
redacted bytes, so a redacted pack still verifies VALID. The signed manifest
records a ``redaction`` descriptor so a reader knows the pack is redacted and
that its chain is a self-consistent integrity check over the redacted event set,
not a linkage proof to the unredacted source chain.

Two boundaries are load-bearing:

* **Only event ``payload_json`` is touched.** The top-level event fields
  (``id``, ``event_type``, ``actor_user_id``, ``resource_type``,
  ``resource_id``, ``request_id``, ``previous_hash``, ``created_at``) are
  structural — they feed the chain hash and the offline re-derivation, so they
  are never rewritten. ``actor_user_id`` is a stable UUID the chain needs; the
  human-readable ``actor_display_name`` lives INSIDE a payload and is redacted.
* **The run record is redacted through the same walk.** Its ``error_detail`` and
  nested ``run_classification.delivered_pr_urls`` are not event-payload keys and
   are in no redaction class, so they are named explicitly as extra keys. The
   per-field provenance table repeats those values; a provenance record whose
   field is redacted keeps its class and qualifier but its value is replaced
   with the same sentinel. A redacted run record that carries a binding snapshot
   also reseals the snapshot identity digest over the redacted snapshot bytes
   (SNAP-05), so the published digest still matches the bytes in the record.

The key vocabulary is reused from :mod:`farna.core.evidence_redaction` (the two
existing classes and their field mapping) rather than re-listed here, so the two
surfaces can never drift.
"""

from __future__ import annotations

from typing import Any, cast

from farna.binding_snapshot_identity import seal_binding_snapshot_payload
from farna.core.evidence_pack.excluded_fields import PACK_EXCLUDED_FIELDS
from farna.core.evidence_redaction import (
    REDACTED_SENTINEL,
    REDACTION_CLASS_FIELDS,
    apply_redaction_with_extra_keys,
)
from farna.core.redaction_vocabulary import PACK_STRUCTURAL_REDACTED_KEYS
from farna.credential_redaction import scrub_credentials

__all__ = [
    "CAPTURE_DEGRADED_EXCLUSION_NOTE",
    "EXCLUSION_MANIFEST_NOTE",
    "PACK_EXCLUDED_FIELDS",
    "PACK_REDACTION_CLASSES",
    "PACK_STRUCTURAL_REDACTED_KEYS",
    "build_exclusion_manifest",
    "build_redaction_descriptor",
    "redact_event_payloads",
    "redact_run_record",
    "scrub_run_record_credentials",
]

#: The redaction classes a redacted pack applies. Both are applied
#: deterministically: this is an explicit export transformation chosen by the
#: admin, not a role-derived decision.
PACK_REDACTION_CLASSES: tuple[str, ...] = ("internal_metadata", "sensitive_output")

#: The signed completeness-boundary note every exclusion manifest carries. The
#: verifier requires this exact text, so it is shared here rather than retyped.
EXCLUSION_MANIFEST_NOTE = "This pack is derived from redacted artefacts; completeness is limited to the signed exclusion manifest."

#: The additional note stamped when the signed run record is capture-degraded
#: (OBS-07). The base completeness-boundary note stays unchanged so the existing
#: manifest schema and verifier remain valid; this field states the degraded
#: state plainly so no reader can treat the record as complete.
CAPTURE_DEGRADED_EXCLUSION_NOTE = "This run record is capture-degraded and is not complete; the affected capture record was replaced with a tombstone."


def _resolved_keys(classes: frozenset[str]) -> frozenset[str]:
    """The full key set a redaction pass replaces (class keys plus extra keys).

    Mirrors :func:`farna.core.evidence_redaction.apply_redaction_with_extra_keys`
    (a class name that is not registered contributes nothing) without emitting
    its per-call warning, so the "fields actually replaced" set can be collected
    with a plain scan.
    """
    keys: set[str] = set(PACK_STRUCTURAL_REDACTED_KEYS)
    for class_name in classes:
        keys |= REDACTION_CLASS_FIELDS.get(class_name, frozenset())
    return frozenset(keys)


def _collect_replaced_keys(value: Any, keys: frozenset[str]) -> set[str]:
    """Field names in *value* that sit in *keys*, at any depth.

    This scans the ORIGINAL structure for exactly the names the walk replaces.
    A non-dict, non-list scalar carries no key of its own and contributes
    nothing.
    """
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys:
                # The walk replaces the value at a covered key wholesale, so a
                # covered key is reported once and its subtree is never walked:
                # a nested ``raw_output`` inside ``config`` is not a separately
                # replaced field.
                found.add(key)
            else:
                found |= _collect_replaced_keys(item, keys)
    elif isinstance(value, list):
        for item in value:
            found |= _collect_replaced_keys(item, keys)
    return found


def redact_event_payloads(events: list[dict[str, Any]], classes: frozenset[str]) -> tuple[list[dict[str, Any]], int, set[str]]:
    """Redact every event's ``payload_json`` through the shared walk.

    Returns ``(redacted_events, changed_event_count, redacted_fields)``:

    * ``redacted_events`` — shallow copies with ``payload_json`` replaced; every
      other event key is left untouched (the chain needs them verbatim). The
      other event values are scalars/``None``, so a shallow ``dict(event)`` copy
      is sufficient to guarantee the input is not mutated — the only mutable
      value, ``payload_json``, is replaced wholesale by the walk's own copy.
    * ``changed_event_count`` — events whose payload carries at least one
      redacted field (including a field already holding a masked sentinel), so
      the offline verifier can reconcile the signed count against the redacted
      artefacts.
    * ``redacted_fields`` — the union of field names replaced across payloads
      (including values duplicated inside a ``field_provenance`` array).

    The input events are never mutated. ``payload_json`` is walked for ANY shape
    — a list or scalar payload is redacted (or returned unchanged) rather than
    skipped, so a non-dict payload cannot fail open.
    """
    resolved = _resolved_keys(classes)
    redacted_events: list[dict[str, Any]] = []
    changed = 0
    fields: set[str] = set()
    for event in events:
        cloned = dict(event)
        payload = cloned.get("payload_json")
        redacted_payload = apply_redaction_with_extra_keys(payload, classes, PACK_STRUCTURAL_REDACTED_KEYS)
        redacted_payload, provenance_fields = _redact_field_provenance_values(redacted_payload, resolved)
        event_fields = _collect_replaced_keys(payload, resolved) | provenance_fields
        if event_fields:
            changed += 1
        fields |= event_fields
        cloned["payload_json"] = redacted_payload
        redacted_events.append(cloned)
    return redacted_events, changed, fields


def _redact_provenance_entries(entries: list[Any], redacted_keys: frozenset[str]) -> tuple[list[Any], set[str]]:
    touched: set[str] = set()
    rebuilt: list[Any] = []
    for entry in entries:
        if not isinstance(entry, dict):
            rebuilt.append(entry)
            continue
        clone = dict(entry)
        field_name = clone.get("field")
        key = field_name.rsplit(".", 1)[-1] if isinstance(field_name, str) else None
        if key in redacted_keys and clone.get("value") is not None:
            clone["value"] = REDACTED_SENTINEL
            touched.add(key)
        rebuilt.append(clone)
    return rebuilt, touched


def _redact_field_provenance_values(node: Any, redacted_keys: frozenset[str]) -> tuple[Any, set[str]]:
    """Replace duplicated values inside any ``field_provenance`` list, at any depth.

    A provenance record names its source field (for example
    ``run_classification.delivered_pr_urls``). When that field's key is in the
    redaction set, the record keeps ``field``, ``provenance_class``, ``method``,
    ``author`` and ``reason`` intact but its ``value`` is replaced with the
    sentinel so the signed artefact cannot leak the redacted value through its
    provenance copy - whether the table rides the run record or an event payload.
    Returns the rebuilt value and the field keys whose values were replaced.
    """
    if isinstance(node, dict):
        rebuilt: dict[str, Any] = {}
        touched: set[str] = set()
        for key, item in node.items():
            if key == "field_provenance" and isinstance(item, list):
                entries, entry_touched = _redact_provenance_entries(item, redacted_keys)
                rebuilt[key] = entries
                touched |= entry_touched
                continue
            new_item, item_touched = _redact_field_provenance_values(item, redacted_keys)
            rebuilt[key] = new_item
            touched |= item_touched
        return rebuilt, touched
    if isinstance(node, list):
        items: list[Any] = []
        touched_items: set[str] = set()
        for item in node:
            new_item, item_touched = _redact_field_provenance_values(item, redacted_keys)
            items.append(new_item)
            touched_items |= item_touched
        return items, touched_items
    return node, set()


def redact_run_record(record: dict[str, Any], classes: frozenset[str]) -> tuple[dict[str, Any], set[str]]:
    """Redact the run/delivery record and report the field names replaced.

    Uses the same any-depth walk as the events, so a nested
    ``run_classification.delivered_pr_urls`` is replaced as well as the
    top-level ``error_detail`` and any class-covered key such as ``snapshot_id``.
    The per-field provenance table keeps its classes and qualifiers while the
    value of any redacted field is sentinel-replaced too. The input record is
    never mutated.
    """
    resolved = _resolved_keys(classes)
    redacted = apply_redaction_with_extra_keys(record, classes, PACK_STRUCTURAL_REDACTED_KEYS)
    redacted, provenance_fields = _redact_field_provenance_values(redacted, resolved)
    fields = _collect_replaced_keys(record, resolved) | provenance_fields
    _reseal_binding_snapshot(redacted)
    return redacted, fields


def _reseal_binding_snapshot(redacted: dict[str, Any]) -> None:
    """Recompute the binding snapshot identity digest over the redacted record.

    The digest covers the rendered snapshot slots; redaction runs after the
    exporter masks and seals the snapshot, so a redacted pack must reseal the
    digest over its final redacted content (the identity fields themselves are
    not redacted).
    """
    snapshot = redacted.get("binding_snapshot")
    if isinstance(snapshot, dict):
        redacted["binding_snapshot"] = seal_binding_snapshot_payload(snapshot)


def scrub_run_record_credentials(record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Scrub credential values from a run record before it is encoded or signed."""
    scrubbed, changed = scrub_credentials(record, sentinel=REDACTED_SENTINEL, scrub_keys=True)
    return cast(dict[str, Any], scrubbed), changed


def build_redaction_descriptor(rule_set: frozenset[str] | tuple[str, ...], redacted_fields: set[str], redacted_event_count: int) -> dict[str, Any]:
    """The signed ``redaction`` descriptor embedded in a redacted pack's manifest.

    Only asserted (not over-claimed): it states that redaction was applied, the
    rule set used, the field names and event count it touched, and that the
    chain was recomputed over the redacted events. It does not claim linkage to
    the unredacted source — that is structurally not provable from a redacted
    pack (see the module docstring).
    """
    return {
        "applied": True,
        "rule_set": sorted(rule_set),
        "redacted_fields": sorted(redacted_fields),
        "redacted_event_count": int(redacted_event_count),
        "chain_recomputed_over_redacted": True,
    }


def build_exclusion_manifest(
    *,
    redacted_fields: set[str],
    excluded_fields: set[str] | frozenset[str] = frozenset(),
    redacted_event_count: int,
    capture_degraded: bool = False,
    degraded_capture_count: int = 0,
    degraded_capture_classes: tuple[str, ...] | list[str] | set[str] = (),
) -> dict[str, Any]:
    """Build the signed inventory of fields omitted or replaced in a pack.

    This is deliberately a lower-bound statement: it enumerates the fields the
    exporter actually redacted (sentinel-replaced) and the run-record fields the
    exporter deliberately omits, without claiming that the source contained no
    other fields. Keeping the two classes separate lets an offline reader
    distinguish replacement by ``[REDACTED]`` from intentional omission.

    When the run's existing capture-degraded state is true (OBS-07), the
    manifest additionally notes it with ``capture_degraded``, the degraded
    capture count and affected classes, and a ``degraded_note`` stating the
    record is not complete. Those keys are additive and only present for a
    capture-degraded run; the base shape and ``note`` stay unchanged so the
    signed manifest schema and offline verifiers remain compatible.
    """
    manifest: dict[str, Any] = {
        "version": "1",
        "redacted_fields": sorted(redacted_fields),
        "excluded_fields": sorted(excluded_fields),
        "redacted_event_count": int(redacted_event_count),
        "note": EXCLUSION_MANIFEST_NOTE,
    }
    if capture_degraded:
        manifest["capture_degraded"] = True
        manifest["degraded_capture_count"] = int(degraded_capture_count)
        manifest["degraded_capture_classes"] = sorted(set(degraded_capture_classes))
        manifest["degraded_note"] = CAPTURE_DEGRADED_EXCLUSION_NOTE
    return manifest
