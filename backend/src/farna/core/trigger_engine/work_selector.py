"""Configurable work-item selector for the cron path (FAR-2931).

A ``cron`` trigger may carry a ``work_selector`` block in its ``config_json``.
When present, the cron fire path stops creating one run per tick and instead
SELECTS work from a tracker (Linear / Jira / GitHub Issues) through the user's
own query, creating one run per selected work item — up to a configurable
work-in-progress (WIP) limit. This turns a plain scheduled pipeline into a
tracker-intake trigger.

Readiness is a USER-OWNED query: the selector never hardcodes a readiness rule.
It forwards ``poll_query`` to the connector's ``query`` (exactly what the
polling trigger path already does) and maps whatever records come back into
work-item references.

This module is deliberately pure (no DB, no connector construction) so the
selection, mapping and WIP-admission rules are fully unit-testable. The cron
fire path (``farna.core.cron_helpers``) owns the connector lifecycle and DB
writes and calls these helpers between its own gated steps.

Shape of the config block::

    "work_selector": {
        "kind": "linear",                 # linear | jira | github
        "connector_instance_id": "<uuid>", # the org's tracker connector
        "poll_query": "issues",            # resource passed to connector.query()
        "wip_limit": 3,                    # max concurrent in-progress runs
        "field_mapping": {"ref": "identifier"},  # record field holding the ref
        "input_template": {"branch": "main"}      # optional per-run payload
    }
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ALLOWED_TRACKER_KINDS",
    "SelectedWorkItem",
    "WipAdmission",
    "WorkSelectorConfig",
    "WorkSelectorConfigError",
    "evaluate_wip_admission",
    "map_records_to_work_items",
    "parse_work_selector",
]

# Trackers a work selector may intake from. This is the SAME set the ticket
# names; a new tracker is a deliberate widening, never an implicit one.
ALLOWED_TRACKER_KINDS: frozenset[str] = frozenset({"linear", "jira", "github"})

# The record field a work item's provenance ref is read from by default. Most
# tracker records expose a stable ``id``; a tracker whose records key on a
# different field (Linear's ``identifier`` such as ``FAR-1``) overrides it via
# ``field_mapping.ref``.
_DEFAULT_REF_FIELD = "id"


class WorkSelectorConfigError(ValueError):
    """Raised when a ``work_selector`` block is present but malformed.

    A malformed selector must refuse the fire loudly rather than silently
    falling back to the single-run cron behaviour, which would run the
    pipeline once with no work item and hide the misconfiguration.
    """


@dataclass(frozen=True)
class WorkSelectorConfig:
    """A validated ``work_selector`` configuration block."""

    kind: str
    connector_instance_id: uuid.UUID
    poll_query: str
    wip_limit: int
    ref_field: str = _DEFAULT_REF_FIELD
    field_mapping: dict[str, str] = field(default_factory=dict)
    input_template: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SelectedWorkItem:
    """One work item selected from a tracker record.

    ``kind`` + ``ref`` are the provenance entry stamped onto the run
    (``run.work_item_refs``); ``record`` is the raw tracker record, carried into
    the run input payload so the pipeline can act on it.
    """

    kind: str
    ref: str
    record: dict[str, Any]


@dataclass(frozen=True)
class WipAdmission:
    """Outcome of applying the WIP limit to a candidate set."""

    admitted: int
    refused: bool
    reason: str | None
    in_progress: int
    wip_limit: int


def _coerce_connector_instance_id(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise WorkSelectorConfigError(f"work_selector.connector_instance_id must be a UUID, got {value!r}") from exc


def _coerce_positive_int(value: Any, *, field_name: str) -> int:
    # ``bool`` is an ``int`` subclass — reject it so ``true`` is never read as 1.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WorkSelectorConfigError(f"work_selector.{field_name} must be a positive integer, got {value!r}")
    return value


def _coerce_str_map(value: Any, *, field_name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise WorkSelectorConfigError(f"work_selector.{field_name} must be an object of string values, got {value!r}")
    for key, entry in value.items():
        if not isinstance(key, str) or not isinstance(entry, str):
            raise WorkSelectorConfigError(f"work_selector.{field_name} must be an object of string values, got {value!r}")
    return dict(value)


def parse_work_selector(config_json: dict[str, Any] | None) -> WorkSelectorConfig | None:
    """Return a validated :class:`WorkSelectorConfig`, or ``None`` when absent.

    ``None`` means "this trigger is a plain cron trigger" and the caller keeps
    its single-run behaviour. A PRESENT but malformed block raises
    :class:`WorkSelectorConfigError` — a misconfiguration must never silently
    degrade to the single-run path.
    """
    if not config_json:
        return None
    block = config_json.get("work_selector")
    if block is None:
        return None
    if not isinstance(block, dict):
        raise WorkSelectorConfigError("work_selector must be an object")

    kind = block.get("kind")
    if kind not in ALLOWED_TRACKER_KINDS:
        allowed = ", ".join(sorted(ALLOWED_TRACKER_KINDS))
        raise WorkSelectorConfigError(f"work_selector.kind must be one of {allowed}, got {kind!r}")

    connector_instance_id = _coerce_connector_instance_id(block.get("connector_instance_id"))

    # ``poll_query`` is the canonical key (mirrors the polling trigger config);
    # ``query`` is accepted as an alias so either reads naturally.
    poll_query = block.get("poll_query", block.get("query"))
    if not isinstance(poll_query, str) or not poll_query.strip():
        raise WorkSelectorConfigError("work_selector.poll_query must be a non-empty string")

    wip_limit = _coerce_positive_int(block.get("wip_limit"), field_name="wip_limit")

    field_mapping = _coerce_str_map(block.get("field_mapping"), field_name="field_mapping")
    ref_field = field_mapping.get("ref") or _DEFAULT_REF_FIELD

    input_template = block.get("input_template") or {}
    if not isinstance(input_template, dict):
        raise WorkSelectorConfigError("work_selector.input_template must be an object")

    return WorkSelectorConfig(
        kind=kind,
        connector_instance_id=connector_instance_id,
        poll_query=poll_query,
        wip_limit=wip_limit,
        ref_field=ref_field,
        field_mapping=field_mapping,
        input_template=dict(input_template),
    )


def _record_ref(record: dict[str, Any], ref_field: str) -> str | None:
    value = record.get(ref_field)
    if value is None:
        return None
    ref = str(value).strip()
    return ref or None


def map_records_to_work_items(records: Any, cfg: WorkSelectorConfig) -> list[SelectedWorkItem]:
    """Map tracker records into deduplicated, provenance-bearing work items.

    A record with no resolvable ref is skipped: a work item that cannot be
    referenced cannot survive as provenance, so it must never become a run.
    Duplicate refs collapse to the first occurrence (a tracker query can return
    the same item twice across pages).
    """
    if not isinstance(records, list):
        return []
    items: list[SelectedWorkItem] = []
    seen: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            continue
        ref = _record_ref(record, cfg.ref_field)
        if ref is None or ref in seen:
            continue
        seen.add(ref)
        items.append(SelectedWorkItem(kind=cfg.kind, ref=ref, record=record))
    return items


def evaluate_wip_admission(
    in_progress: int,
    wip_limit: int,
    candidate_count: int,
) -> WipAdmission:
    """Decide how many candidates may start without breaching the WIP limit.

    ``in_progress`` is the number of runs this trigger already has occupying a
    slot. The admission is ``min(wip_limit - in_progress, candidate_count)``,
    floored at zero. When candidates exist but none may start, ``refused`` is
    True with reason ``wip_limit`` — the caller records an explicit refusal
    event rather than silently doing nothing.
    """
    remaining = max(wip_limit - max(in_progress, 0), 0)
    admitted = min(remaining, max(candidate_count, 0))
    refused = candidate_count > 0 and admitted == 0
    return WipAdmission(
        admitted=admitted,
        refused=refused,
        reason="wip_limit" if refused else None,
        in_progress=in_progress,
        wip_limit=wip_limit,
    )
