"""Unit tests for the cron work-item selector (FAR-2931).

Pure-logic coverage of parsing, record→work-item mapping (provenance), and the
work-in-progress admission rule that the cron fire path relies on.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from farna.core.trigger_engine.work_selector import (
    ALLOWED_TRACKER_KINDS,
    WorkSelectorConfig,
    WorkSelectorConfigError,
    evaluate_wip_admission,
    map_records_to_work_items,
    parse_work_selector,
)


def _cfg(**overrides: Any) -> WorkSelectorConfig:
    base: dict[str, Any] = {
        "kind": "linear",
        "connector_instance_id": uuid.uuid4(),
        "poll_query": "issues",
        "wip_limit": 3,
    }
    base.update(overrides)
    return WorkSelectorConfig(**base)


# ---------------------------------------------------------------------------
# parse_work_selector
# ---------------------------------------------------------------------------


class TestParseWorkSelector:
    def test_absent_returns_none(self) -> None:
        assert parse_work_selector({}) is None
        assert parse_work_selector(None) is None
        assert parse_work_selector({"input_template": {}}) is None

    def test_valid_block_parses(self) -> None:
        cid = uuid.uuid4()
        cfg = parse_work_selector(
            {
                "work_selector": {
                    "kind": "jira",
                    "connector_instance_id": str(cid),
                    "poll_query": "JQL",
                    "wip_limit": 5,
                    "field_mapping": {"ref": "key"},
                }
            }
        )
        assert cfg is not None
        assert cfg.kind == "jira"
        assert cfg.connector_instance_id == cid
        assert cfg.poll_query == "JQL"
        assert cfg.wip_limit == 5
        assert cfg.ref_field == "key"

    def test_query_alias_accepted(self) -> None:
        cfg = parse_work_selector({"work_selector": {"kind": "github", "connector_instance_id": str(uuid.uuid4()), "query": "open", "wip_limit": 1}})
        assert cfg is not None
        assert cfg.poll_query == "open"

    @pytest.mark.parametrize("kind", sorted(ALLOWED_TRACKER_KINDS))
    def test_every_allowed_kind_parses(self, kind: str) -> None:
        cfg = parse_work_selector({"work_selector": {"kind": kind, "connector_instance_id": str(uuid.uuid4()), "poll_query": "q", "wip_limit": 1}})
        assert cfg is not None
        assert cfg.kind == kind

    def test_non_dict_block_refused(self) -> None:
        with pytest.raises(WorkSelectorConfigError, match="must be an object"):
            parse_work_selector({"work_selector": "linear"})

    def test_unknown_kind_refused(self) -> None:
        with pytest.raises(WorkSelectorConfigError, match="kind must be one of"):
            parse_work_selector({"work_selector": {"kind": "asana", "connector_instance_id": str(uuid.uuid4()), "poll_query": "q", "wip_limit": 1}})

    def test_bad_connector_id_refused(self) -> None:
        with pytest.raises(WorkSelectorConfigError, match="connector_instance_id"):
            parse_work_selector({"work_selector": {"kind": "linear", "connector_instance_id": "not-a-uuid", "poll_query": "q", "wip_limit": 1}})

    @pytest.mark.parametrize("wip", [0, -1, True, "3", 2.5])
    def test_bad_wip_limit_refused(self, wip: Any) -> None:
        with pytest.raises(WorkSelectorConfigError, match="wip_limit"):
            parse_work_selector({"work_selector": {"kind": "linear", "connector_instance_id": str(uuid.uuid4()), "poll_query": "q", "wip_limit": wip}})

    def test_missing_query_refused(self) -> None:
        with pytest.raises(WorkSelectorConfigError, match="poll_query"):
            parse_work_selector({"work_selector": {"kind": "linear", "connector_instance_id": str(uuid.uuid4()), "wip_limit": 1}})

    def test_bad_field_mapping_refused(self) -> None:
        with pytest.raises(WorkSelectorConfigError, match="field_mapping"):
            parse_work_selector(
                {
                    "work_selector": {
                        "kind": "linear",
                        "connector_instance_id": str(uuid.uuid4()),
                        "poll_query": "q",
                        "wip_limit": 1,
                        "field_mapping": {"ref": 5},
                    }
                }
            )


# ---------------------------------------------------------------------------
# map_records_to_work_items
# ---------------------------------------------------------------------------


class TestMapRecordsToWorkItems:
    def test_maps_refs_and_dedupes(self) -> None:
        cfg = _cfg()
        records = [{"id": "a"}, {"id": "b"}, {"id": "a"}, "not-a-dict", {"title": "no id"}]
        items = map_records_to_work_items(records, cfg)
        assert [item.ref for item in items] == ["a", "b"]
        assert items[0].kind == "linear"

    def test_custom_ref_field(self) -> None:
        cfg = _cfg(ref_field="identifier")
        items = map_records_to_work_items([{"identifier": "FAR-1"}, {"id": "ignored"}], cfg)
        assert [item.ref for item in items] == ["FAR-1"]

    def test_non_list_records_yields_nothing(self) -> None:
        assert not map_records_to_work_items(None, _cfg())
        assert not map_records_to_work_items({"id": "a"}, _cfg())

    def test_empty_ref_skipped(self) -> None:
        assert not map_records_to_work_items([{"id": ""}, {"id": None}], _cfg())


# ---------------------------------------------------------------------------
# evaluate_wip_admission
# ---------------------------------------------------------------------------


class TestEvaluateWipAdmission:
    def test_admits_remaining_capacity(self) -> None:
        admission = evaluate_wip_admission(in_progress=1, wip_limit=3, candidate_count=5)
        assert admission.admitted == 2
        assert not admission.refused

    def test_caps_at_candidate_count(self) -> None:
        admission = evaluate_wip_admission(in_progress=0, wip_limit=5, candidate_count=2)
        assert admission.admitted == 2

    def test_refuses_when_full(self) -> None:
        admission = evaluate_wip_admission(in_progress=3, wip_limit=3, candidate_count=4)
        assert admission.admitted == 0
        assert admission.refused is True
        assert admission.reason == "wip_limit"

    def test_no_candidates_is_not_a_refusal(self) -> None:
        admission = evaluate_wip_admission(in_progress=3, wip_limit=3, candidate_count=0)
        assert admission.admitted == 0
        assert admission.refused is False
        assert admission.reason is None

    def test_over_limit_floors_at_zero(self) -> None:
        admission = evaluate_wip_admission(in_progress=5, wip_limit=3, candidate_count=1)
        assert admission.admitted == 0
        assert admission.refused is True
