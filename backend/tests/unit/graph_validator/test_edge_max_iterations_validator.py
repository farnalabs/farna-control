"""Unit tests for the shared edge ``max_iterations`` write-model validator."""

from __future__ import annotations

import pytest

from farna.core.graph_validator._types import validate_edge_max_iterations


def test_none_passes_through_as_none():
    assert validate_edge_max_iterations(None) is None


@pytest.mark.parametrize("value", [0, 1, 7])
def test_non_negative_int_is_returned_unchanged(value: int):
    assert validate_edge_max_iterations(value) == value


@pytest.mark.parametrize("value", [-1, True, False, "5", 1.5, [], {}])
def test_invalid_values_raise_value_error(value: object):
    with pytest.raises(ValueError, match=r"^max_iterations must be a non-negative integer$"):
        validate_edge_max_iterations(value)
