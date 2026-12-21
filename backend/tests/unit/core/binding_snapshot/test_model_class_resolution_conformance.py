"""SNAP-03 conformance proofs: served class, unserved refusal and declared fallback."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.unit.core.binding_snapshot._model_class_conformance import (
    CONFORMANCE_CASES,
    ModelClassConformanceCase,
    run_model_class_conformance_case,
)

from farna.model_class_resolution import (
    DECLARED_FALLBACK_ORIGIN,
    MODEL_CLASS_NOT_SERVED_ERROR_CODE,
    SERVED_CLASS_ORIGIN,
)

_CASES_BY_NAME = {case.name: case for case in CONFORMANCE_CASES}


@pytest.mark.parametrize("case", CONFORMANCE_CASES, ids=[case.name for case in CONFORMANCE_CASES])
def test_model_class_resolution_conformance(case: ModelClassConformanceCase, tmp_path: Path) -> None:
    outcome = run_model_class_conformance_case(case, tmp_path)
    if case.expected_error_code is not None:
        assert outcome.error_code == case.expected_error_code
        assert case.requested_class in outcome.error_detail
        assert "model endpoint gateway" in outcome.error_detail
        assert not outcome.served_identities
        assert outcome.node_served_identity is None
        assert outcome.node_served_origin is None
        return
    assert outcome.error_code is None
    assert outcome.served_identities == (case.expected_served_identity,)
    assert outcome.requested_classes == (case.requested_class,)
    assert outcome.node_served_identity == case.expected_served_identity
    assert outcome.node_served_origin == case.expected_served_origin
    assert case.expected_served_origin in outcome.origins
    assert outcome.served_provenance_class == "derived"
    assert outcome.served_provenance_method == "run_snapshot.node_model_served_identity_resolution"
    assert outcome.class_resolutions == (
        {
            "node_id": "conformance-node",
            "requested_class": case.requested_class,
            "served_identity": case.expected_served_identity,
            "origin": case.expected_served_origin,
        },
    )


def test_conformance_cases_cover_served_unserved_and_declared_fallback() -> None:
    assert set(_CASES_BY_NAME) == {
        "served_class_success",
        "unserved_class_refused",
        "declared_fallback_recorded",
    }
    assert _CASES_BY_NAME["unserved_class_refused"].expected_error_code == MODEL_CLASS_NOT_SERVED_ERROR_CODE


def test_declared_fallback_records_distinct_served_identity_and_origin(tmp_path: Path) -> None:
    served_dir = tmp_path / "served"
    served_dir.mkdir()
    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()
    served = run_model_class_conformance_case(_CASES_BY_NAME["served_class_success"], served_dir)
    fallback = run_model_class_conformance_case(_CASES_BY_NAME["declared_fallback_recorded"], fallback_dir)
    assert fallback.served_identities != served.served_identities
    assert fallback.node_served_origin == DECLARED_FALLBACK_ORIGIN
    assert served.node_served_origin == SERVED_CLASS_ORIGIN
    assert fallback.node_served_origin != served.node_served_origin
    assert fallback.requested_classes == ("builder",)
    assert fallback.node_served_identity == "gateway/cheap-fallback"
