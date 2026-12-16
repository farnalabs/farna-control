"""Property tests for the run node-output diff (``POST /api/v1/runs/diff``).

FAR-3200. These tests exercise the REAL implementation, not a reimplementation
of it:

* ``farna.api.routes.runs._node_output_for_diff`` masks the stored node output
  (``_mask_output_value``) and serialises it with ``json.dumps(..., indent=2)``.
* ``farna.api.routes.runs._build_diff_lines`` splits that text into lines and
  walks them with ``farna.core.line_diff.iter_line_diffs``
  (``difflib.SequenceMatcher``), returning ``(rows, has_diff)``.
* ``farna.views.AgentOutputDiffView`` renders those rows as a textual diff
  (added / removed / unchanged lines with per-side line numbers).

So the diff is a LINE diff over the pretty-printed JSON, not a structural JSON
diff. That distinction fixes how "order" behaves: ``json.dumps`` preserves
mapping insertion order, therefore re-ordering a mapping's keys is a textual
change (removed + added rows) even though the mapping is semantically equal.
That contract is pinned explicitly in ``TestOrderSemantics`` so a future change
to it is a deliberate decision rather than a silent drift.

The properties proved here are the ones the diff's trustworthiness rests on:
reflexivity, determinism (including across hash seeds), attribution, and
totality. Every assertion is made against the real diff output structure.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, given, settings

from farna.api.routes.runs import _build_diff_lines, _node_output_for_diff

_NODE = "node"

_DIFF_SETTINGS = settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# JSON-like values: scalars recursively wrapped in lists and string-keyed maps.
# Floats exclude NaN/Infinity because stored run outputs are real JSON.
_JSON_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(10**9), max_value=10**9),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=20),
)
_JSON_VALUES = st.recursive(
    _JSON_SCALARS,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.text(max_size=8), children, max_size=4),
    ),
    max_leaves=20,
)
# A top-level ``None`` is excluded from the hypothesis strategies on purpose:
# ``node_return`` uses ``outputs.get(node_id)``, so a stored ``None`` is
# indistinguishable from an absent node and the route 404s before diffing.
# Top-level nulls are covered textually in ``TestTotality`` instead.
_JSON_TOP_VALUES = st.one_of(
    st.booleans(),
    st.integers(min_value=-(10**9), max_value=10**9),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=20),
    st.lists(_JSON_VALUES, max_size=4),
    st.dictionaries(st.text(max_size=8), _JSON_VALUES, max_size=4),
)


def _serialise(value: Any) -> str:
    """Serialise one side exactly as the endpoint does (mask, then ``json.dumps``)."""
    _, text = _node_output_for_diff({_NODE: value}, _NODE, "run-label")
    return text


def _diff(value_a: Any, value_b: Any) -> tuple[list[tuple[str, str, int | None, int | None]], bool]:
    """Diff two outputs through the real mask -> serialise -> line-diff pipeline."""
    rows, has_diff = _build_diff_lines(_serialise(value_a), _serialise(value_b))
    return [(row.type, row.content, row.line_a, row.line_b) for row in rows], has_diff


def _assert_total_accounting(
    text_a: str,
    text_b: str,
    rows: list[tuple[str, str, int | None, int | None]],
) -> None:
    """Assert the rows are a total, non-overlapping, correctly-attributed walk.

    Every line of each side is accounted for exactly once, in order, and each
    row's content matches the side it claims to come from. This is the
    structural truth behind ``added`` / ``removed`` / ``unchanged``.
    """
    lines_a = text_a.splitlines(keepends=True)
    lines_b = text_b.splitlines(keepends=True)

    covered_a = [line_a for kind, _, line_a, _ in rows if kind != "added"]
    covered_b = [line_b for kind, _, _, line_b in rows if kind != "removed"]
    assert covered_a == list(range(1, len(lines_a) + 1))
    assert covered_b == list(range(1, len(lines_b) + 1))

    for kind, content, line_a, line_b in rows:
        if kind == "added":
            assert line_a is None
            assert line_b is not None
            assert content == lines_b[line_b - 1].rstrip("\n")
        elif kind == "removed":
            assert line_a is not None
            assert line_b is None
            assert content == lines_a[line_a - 1].rstrip("\n")
        else:
            assert kind == "unchanged"
            assert line_a is not None
            assert line_b is not None
            assert content == lines_a[line_a - 1].rstrip("\n")
            assert content == lines_b[line_b - 1].rstrip("\n")


class TestReflexivity:
    """Property 1: a value diffed against itself is empty."""

    @given(value=_JSON_TOP_VALUES)
    @_DIFF_SETTINGS
    def test_self_diff_reproduces_every_line_unchanged(self, value: Any) -> None:
        text = _serialise(value)
        rows, has_diff = _build_diff_lines(text, text)
        actual = [(row.type, row.content, row.line_a, row.line_b) for row in rows]
        expected = [("unchanged", line.rstrip("\n"), index, index) for index, line in enumerate(text.splitlines(keepends=True), start=1)]
        assert actual == expected
        assert has_diff is False

    @given(value=_JSON_TOP_VALUES)
    @_DIFF_SETTINGS
    def test_self_diff_through_the_pipeline_has_no_changed_row(self, value: Any) -> None:
        rows, has_diff = _diff(value, value)
        changed = [row for row in rows if row[0] != "unchanged"]
        assert not changed
        assert has_diff is False


class TestDeterminism:
    """Property 2: identical inputs always yield identical output."""

    @given(value_a=_JSON_TOP_VALUES, value_b=_JSON_TOP_VALUES)
    @_DIFF_SETTINGS
    def test_repeated_calls_produce_identical_rows(self, value_a: Any, value_b: Any) -> None:
        first, first_has_diff = _diff(value_a, value_b)
        second, second_has_diff = _diff(value_a, value_b)
        third, third_has_diff = _diff(value_a, value_b)
        assert second == first
        assert third == first
        assert second_has_diff == first_has_diff
        assert third_has_diff == first_has_diff

    @given(value_a=_JSON_TOP_VALUES, value_b=_JSON_TOP_VALUES)
    @_DIFF_SETTINGS
    def test_has_diff_matches_serialised_text_equality(self, value_a: Any, value_b: Any) -> None:
        text_a = _serialise(value_a)
        text_b = _serialise(value_b)
        rows, has_diff = _build_diff_lines(text_a, text_b)
        assert has_diff == (text_a != text_b)
        changed_rows = [row for row in rows if row.type != "unchanged"]
        assert bool(changed_rows) == has_diff

    def test_line_walk_is_identical_across_hash_seeds(self) -> None:
        """The same serialised pair diffs identically under two hash seeds.

        Cross-process half of determinism: it proves no set/hash iteration order
        leaks into the row order. ``json.dumps`` (insertion order) and regex
        masking have no hash dependence, so the only seed-sensitive component is
        ``difflib``'s walk - which is what the child process exercises, on the
        exact texts the parent serialised. The fingerprint is asserted non-empty
        (no vacuous pass) and matched against the parent's own rows, so the child
        is provably running the same walk, not some parallel copy.
        """
        text_a = _serialise(_SEED_PAIR_A)
        text_b = _serialise(_SEED_PAIR_B)
        rows, _ = _build_diff_lines(text_a, text_b)
        local = [[row.type, row.content, row.line_a, row.line_b] for row in rows]
        with_seed_zero = _child_line_walk_under_seed("0", text_a, text_b)
        with_seed_other = _child_line_walk_under_seed("987654321", text_a, text_b)
        assert with_seed_zero
        assert with_seed_zero == with_seed_other
        assert with_seed_zero == local


_SEED_PAIR_A: dict[str, Any] = {
    "alpha": 1,
    "beta": [1, 2, {"gamma": None}],
    "delta": {"x": True, "y": "text"},
    "epsilon": [],
}
_SEED_PAIR_B: dict[str, Any] = {
    "alpha": 2,
    "beta": [1, 2, {"gamma": None}, 4],
    "delta": {"x": False, "y": "text"},
    "zeta": "added",
}

# Kept deliberately light: importing ``farna.api.routes.runs`` in a child
# interpreter pulls the whole pipeline-engine graph and is far too slow for a
# test subprocess, so the child walks the parent's serialised lines with the
# SAME shared walker the route uses (``farna.core.line_diff.iter_line_diffs``).
_SEED_PROBE_SCRIPT = """
import json
import sys

from farna.core.line_diff import iter_line_diffs

payload = json.loads(sys.stdin.read())
rows = [list(row) for row in iter_line_diffs(payload["lines_a"], payload["lines_b"])]
print(json.dumps(rows))
"""


def _child_line_walk_under_seed(seed: str, text_a: str, text_b: str) -> list[list[object]]:
    """Walk the serialised lines in a fresh interpreter with ``PYTHONHASHSEED`` set."""
    payload = json.dumps(
        {
            "lines_a": text_a.splitlines(keepends=True),
            "lines_b": text_b.splitlines(keepends=True),
        }
    )
    env = {**os.environ, "PYTHONHASHSEED": seed}
    completed = subprocess.run(  # noqa: S603 - fixed argv, sys.executable, no shell, no untrusted input
        [sys.executable, "-c", _SEED_PROBE_SCRIPT],
        input=payload,
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        check=True,
    )
    return json.loads(completed.stdout)


class TestOrderSemantics:
    """Property 3, as the textual diff actually contracts it.

    The ticket assumed a structural JSON diff where re-ordering mapping keys is
    a no-op. The implementation is a line diff over ``json.dumps(indent=2)``,
    which preserves insertion order, so a key re-order is a textual change.
    These tests pin that real contract (and its determinism); they do not claim
    key-order insensitivity.
    """

    def test_mapping_key_reorder_is_reported_as_a_textual_change(self) -> None:
        rows, has_diff = _diff({"a": 1, "b": 2}, {"b": 2, "a": 1})
        assert has_diff is True
        assert {"added", "removed"} <= {row[0] for row in rows}

    def test_mapping_key_reorder_diff_is_deterministic(self) -> None:
        first = _diff({"a": 1, "b": 2}, {"b": 2, "a": 1})
        second = _diff({"a": 1, "b": 2}, {"b": 2, "a": 1})
        assert first == second

    def test_identical_mapping_keeps_its_own_order_as_unchanged(self) -> None:
        ordered = {"a": 1, "b": 2, "c": 3}
        rows, has_diff = _diff(ordered, {"a": 1, "b": 2, "c": 3})
        assert has_diff is False
        assert all(row[0] == "unchanged" for row in rows)

    def test_list_reorder_is_reported_as_a_change(self) -> None:
        rows, has_diff = _diff([1, 2, 3], [3, 2, 1])
        assert has_diff is True
        assert {"added", "removed"} <= {row[0] for row in rows}

    def test_list_order_change_is_attributed_to_the_moved_element(self) -> None:
        rows, _ = _diff(["alpha", "beta", "gamma"], ["gamma", "beta", "alpha"])
        added = [content.strip() for kind, content, _, _ in rows if kind == "added"]
        removed = [content.strip() for kind, content, _, _ in rows if kind == "removed"]
        assert any("alpha" in line for line in added)
        assert any("alpha" in line for line in removed)


class TestAttribution:
    """Property 4: a one-sided value is reported on exactly the correct side."""

    @given(value_a=_JSON_TOP_VALUES, value_b=_JSON_TOP_VALUES)
    @_DIFF_SETTINGS
    def test_rows_are_a_total_and_correctly_attributed_walk(self, value_a: Any, value_b: Any) -> None:
        text_a = _serialise(value_a)
        text_b = _serialise(value_b)
        rows, _ = _build_diff_lines(text_a, text_b)
        as_tuples = [(row.type, row.content, row.line_a, row.line_b) for row in rows]
        _assert_total_accounting(text_a, text_b, as_tuples)

    def test_value_only_on_side_b_is_added_and_never_removed(self) -> None:
        # The extra key is FIRST in B so neighbouring lines keep their commas
        # and attribution is not muddied by trailing-comma churn.
        rows, has_diff = _diff({"only": "alpha", "shared": "same"}, {"extra": "on-b", "only": "alpha", "shared": "same"})
        assert has_diff is True
        added = [content for kind, content, _, _ in rows if kind == "added"]
        removed = [content for kind, content, _, _ in rows if kind == "removed"]
        assert len([line for line in added if "on-b" in line]) == 1
        assert not [line for line in removed if "on-b" in line]

    def test_value_only_on_side_a_is_removed_and_never_added(self) -> None:
        rows, has_diff = _diff({"gone": "on-a", "shared": "same"}, {"shared": "same"})
        assert has_diff is True
        added = [content for kind, content, _, _ in rows if kind == "added"]
        removed = [content for kind, content, _, _ in rows if kind == "removed"]
        assert len([line for line in removed if "on-a" in line]) == 1
        assert not [line for line in added if "on-a" in line]

    def test_changed_value_is_removed_on_a_and_added_on_b(self) -> None:
        # NOTE: the key must not be credential-shaped, or ``_mask_output_value``
        # would mask both sides to the same placeholder (see ``is_sensitive_key``).
        rows, has_diff = _diff({"label": "before", "pad": 0}, {"label": "after", "pad": 0})
        assert has_diff is True
        removed = [content for kind, content, _, _ in rows if kind == "removed"]
        added = [content for kind, content, _, _ in rows if kind == "added"]
        assert len([line for line in removed if "before" in line]) == 1
        assert len([line for line in added if "after" in line]) == 1
        assert not [line for line in removed if "after" in line]
        assert not [line for line in added if "before" in line]


def _nest(depth: int) -> Any:
    value: Any = "leaf"
    for _ in range(depth):
        value = {"k": value}
    return value


def _large_list(size: int) -> list[int]:
    values = list(range(size))
    values[size // 2] = -1
    return values


# Bounded awkward-input sweep: (label, value_a, value_b). Includes deeply nested
# structures, mixed types at the same key, nulls, empty containers and very
# large values. Nothing here may raise, and each pair must still be a total,
# correctly-attributed walk.
_TOTALITY_CASES: tuple[tuple[str, Any, Any], ...] = (
    ("nested-null", {"x": None}, {"x": None}),
    ("null-to-value", {"x": None}, {"x": 1}),
    ("null-only-key-a", {"x": None}, {"y": None}),
    ("empty-dict-self", {}, {}),
    ("empty-list-self", [], []),
    ("empty-dict-vs-list", {}, []),
    ("empty-list-vs-dict", [], {}),
    ("string-vs-int", "", 0),
    ("bool-vs-int", True, 1),
    ("deeply-nested", _nest(60), _nest(60)),
    ("deeply-nested-changed", _nest(60), {**_nest(59), "k": "other"}),
    ("mixed-int-vs-list", {"k": 1}, {"k": [1, 2]}),
    ("mixed-list-vs-dict", {"k": [1]}, {"k": {"a": 1}}),
    ("mixed-str-vs-null", {"k": "v"}, {"k": None}),
    ("mixed-bool-vs-str", {"k": False}, {"k": "false"}),
    ("unicode", {"k": "caf\u00e9 \u4e16\u754c"}, {"k": "caf\u00e9 \u4e16\u754c!"}),
    ("embedded-newline-and-quote", {"k": 'line1\nline2 "q"'}, {"k": 'line1\nline2 "q"!'}),
    ("large-string", {"k": "x" * 200_000}, {"k": "x" * 200_000 + "y"}),
    ("large-int", {"k": 10**400}, {"k": 10**400 + 1}),
    ("large-float", {"k": 1.7976931348623157e308}, {"k": 1.0}),
    ("large-list", {"k": _large_list(4000)}, {"k": [*_large_list(4000), 7]}),
    ("many-keys", {f"k{i}": i for i in range(1500)}, {f"k{i}": i for i in range(1500)}),
)


class TestTotality:
    """Property 5: no input pair raises and every pair is a valid total walk."""

    @pytest.mark.parametrize(("label", "value_a", "value_b"), _TOTALITY_CASES, ids=[case[0] for case in _TOTALITY_CASES])
    def test_awkward_pair_does_not_raise_and_is_a_total_walk(self, label: str, value_a: Any, value_b: Any) -> None:
        text_a = _serialise(value_a)
        text_b = _serialise(value_b)
        rows, has_diff = _build_diff_lines(text_a, text_b)
        as_tuples = [(row.type, row.content, row.line_a, row.line_b) for row in rows]
        _assert_total_accounting(text_a, text_b, as_tuples)
        assert has_diff == (text_a != text_b)
        repeat_rows, repeat_has_diff = _build_diff_lines(text_a, text_b)
        assert [(row.type, row.content, row.line_a, row.line_b) for row in repeat_rows] == as_tuples
        assert repeat_has_diff == has_diff

    @given(value_a=_JSON_TOP_VALUES, value_b=_JSON_TOP_VALUES)
    @_DIFF_SETTINGS
    def test_arbitrary_json_pair_never_raises(self, value_a: Any, value_b: Any) -> None:
        rows, has_diff = _diff(value_a, value_b)
        assert isinstance(has_diff, bool)
        assert all(row[0] in {"unchanged", "added", "removed"} for row in rows)

    def test_empty_text_pair_produces_no_rows(self) -> None:
        rows, has_diff = _build_diff_lines("", "")
        assert not rows
        assert has_diff is False

    def test_raw_text_pair_is_still_a_total_walk(self) -> None:
        text_pairs = (
            ("", "x"),
            ("x", ""),
            ("x" * 50_000, "x" * 50_000 + "y"),
            ("a\nb\nc", "c\nb\na"),
            # top-level nulls: the route cannot receive a ``None`` node output
            # (it 404s as absent), but the diff itself handles the text.
            ("null", "null"),
            ("null", "1"),
        )
        for text_a, text_b in text_pairs:
            rows, has_diff = _build_diff_lines(text_a, text_b)
            as_tuples = [(row.type, row.content, row.line_a, row.line_b) for row in rows]
            _assert_total_accounting(text_a, text_b, as_tuples)
            assert has_diff == (text_a != text_b)


def test_serialised_text_has_only_structural_newlines() -> None:
    """A newline inside a string value cannot fabricate or hide a diff line.

    ``json.dumps`` escapes embedded newlines, so the line count is driven by the
    structure alone. This is what makes a line diff of JSON meaningful.
    """
    value = {"k": "line1\nline2", "j": "line3"}
    text = _serialise(value)
    assert text == json.dumps({"k": "line1\nline2", "j": "line3"}, indent=2)
    assert "\\n" in text
    assert text.splitlines() == ["{", '  "k": "line1\\nline2",', '  "j": "line3"', "}"]
