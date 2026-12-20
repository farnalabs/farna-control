"""Unit tests for ``scripts/run_check_prove_the_fix.py`` (FAR-2701).

The prove-the-fix gate is what turns "the suite is green" into "the change is
proven": a PR that touches ``backend/src/**`` or ``frontend/src/**`` must name
one test in its body, and that test must exist, be changed by the same PR, and
not be skipped, xfailed, or vacuous.

Two defects shipped in untested branches of this script, which is why this file
pins every branch rather than only the happy path:

* ``_skip_reason`` only looked at the function's OWN decorators, so a module
  that skips everything with a module-level ``pytestmark`` (the real instance was
  ``tests/unit/test_merge_queue_fixer_dedupe_harness.py``) and a class-level
  ``@pytest.mark.skip`` both passed the gate as "proving" tests;
* nothing exercised the marker parser's fenced/HTML-comment stripping, the path
  confinement, or the frontend spec resolution.

The tests drive the real module in a throwaway repository built under
``tmp_path``, so the AST parsing, the path resolution and the diff-shape rules
run for real - no mocks of the thing under test.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "run_check_prove_the_fix.py"
    if _script_path.exists():
        break
else:  # pragma: no cover - the repository always ships the script
    raise RuntimeError("Could not locate scripts/run_check_prove_the_fix.py")

_loader = SourceFileLoader("run_check_prove_the_fix", str(_script_path))
_module = module_from_spec(spec_from_loader("run_check_prove_the_fix", _loader))
assert _module is not None, "could not build the prove-the-fix module spec"
sys.modules[_loader.name] = _module
_loader.exec_module(_module)

_PROBE_MODULE = "backend/tests/unit/test_probe.py"
_SPEC_MODULE = "frontend/src/__tests__/ActionRow.spec.ts"
_PRODUCT_FILE = "backend/src/farna/thing.py"
_REPO_ROOT = _script_path.parents[1]

_PROBE_SOURCE = '''\
"""Fake pytest module used by the prove-the-fix unit tests."""

import unittest

import pytest


def test_runs():
    assert 1 + 1 == 2


@pytest.mark.skip(reason="not ready")
def test_function_skipped():
    assert True


@pytest.mark.xfail
def test_function_xfail():
    assert True


def test_body_skipped():
    pytest.skip("environment")


class TestGroup:
    def test_plain_member(self):
        assert 1 + 1 == 2

    @pytest.mark.skipif(True, reason="platform")
    def test_member_skipped(self):
        assert True


@pytest.mark.skip
class TestSkippedGroup:
    def test_member_of_skipped_class(self):
        assert True


class TestClassBodyMarked:
    pytestmark = pytest.mark.skip(reason="class harness unavailable")

    def test_member_of_class_body_pytestmark(self):
        assert True


class TestUnittestSkipped:
    @unittest.skip("legacy suite")
    def test_member_unittest_skip(self):
        assert True
'''

_EXPECTED_FAILURE_MODULE = "backend/tests/unit/test_expected_failure.py"
_EXPECTED_FAILURE_SOURCE = '''\
"""A module whose test is marked as an expected unittest failure."""

import unittest


class TestExpectedFailure(unittest.TestCase):
    @unittest.expectedFailure
    def test_known_broken(self):
        self.assertEqual(1, 2)
'''

_MODULE_SKIP_CALL_MODULE = "backend/tests/unit/test_module_skip_call.py"
_MODULE_SKIP_CALL_SOURCE = '''\
"""A module that skips collection outright."""

import pytest

pytest.skip("suite disabled", allow_module_level=True)


def test_never_collected():
    assert True
'''

_MODULE_IMPORTORSKIP_MODULE = "backend/tests/unit/test_module_importorskip.py"
_MODULE_IMPORTORSKIP_SOURCE = '''\
"""A module that skips collection when an optional dependency is absent."""

import pytest

optional = pytest.importorskip("a_module_that_is_never_installed")


def test_never_collected():
    assert True
'''

_MARKED_MODULE = "backend/tests/unit/test_module_marked.py"
_MARKED_SOURCE = '''\
"""A module whose pytestmark skips every test in it."""

import pytest

pytestmark = pytest.mark.skipif(True, reason="harness unavailable")


def test_module_level_skip():
    assert True
'''

_LIST_MARKED_MODULE = "backend/tests/unit/test_list_marked.py"
_LIST_MARKED_SOURCE = '''\
"""A module whose pytestmark list xfails every test in it."""

import pytest

pytestmark = [pytest.mark.xfail]


def test_module_level_list_xfail():
    assert True
'''

_SPEC_SOURCE = """\
import { describe, expect, it } from 'vitest'

describe('ActionRow', () => {
  it('stacks below sm', () => {
    expect(true).toBe(true)
  })

  it.skip('is paused for now', () => {
    expect(true).toBe(true)
  })
})
"""

_DISABLED_SPEC_MODULE = "frontend/src/__tests__/DisabledBlock.spec.ts"
_DISABLED_SPEC_SOURCE = """\
import { describe, expect, it } from 'vitest'

// A whole block parked behind a disabled describe: nothing inside it runs.
describe.skip('DisabledBlock', () => {
  it('never runs in CI', () => {
    expect(true).toBe(true)
  })
})
"""

_PARAM_SPEC_MODULE = "frontend/tests/e2e/Parameterised.spec.ts"
_PARAM_SPEC_SOURCE = """\
import { expect, test } from '@playwright/test'

const paths = ['/settings/mcp', '/runs']

for (const path of paths) {
  test(`authenticated ${path} has no violations (light theme)`, { tag: '@regression' }, async ({ page }) => {
    await page.goto(path)
    expect(true).toBe(true)
  })
}

// The placeholder is the WHOLE prefix, the shape nine declared titles in the real
// tree use. A fabricated prefix must never resolve against it.
const pagePaths = ['/settings/mcp', '/admin']

for (const pagePath of pagePaths) {
  test(`${pagePath} has no WCAG AA violations when authenticated`, { tag: '@regression' }, async ({ page }) => {
    await page.goto(pagePath)
    expect(true).toBe(true)
  })
}

test.skip(`parameterised ${path} is parked for now`, async () => {
  expect(true).toBe(true)
})

test.fixme(`parameterised ${path} is a known fixme`, async () => {
  expect(true).toBe(true)
})

// The same declared title twice. The SKIPPED one comes FIRST on purpose: a
// first-match implementation would reject the ref, so this pins the "any
// runnable match wins" relaxation rather than passing under first-match too.
test.skip(`shared ${token} case`, async () => {
  expect(true).toBe(true)
})

test(`shared ${token} case`, async () => {
  expect(true).toBe(true)
})

// Commas in a title: `marker_refs` reads a comma as "one test per Proves: line",
// so these can never be pasted as a ref and must never be suggested.
test('renders audit events with timestamp, badge, actor, target and summary', async () => {
  expect(true).toBe(true)
})

test('validates the payload schema, version and checksum', async () => {
  expect(true).toBe(true)
})

// The comma-free near neighbour of the first comma title above.
test('renders audit events with timestamp badges and actors', async () => {
  expect(true).toBe(true)
})

test('renders (A) v1.0 badge', async () => {
  expect(true).toBe(true)
})
"""


def _make_repo(root: Path) -> Path:
    """A minimal repo holding both test trees the checker resolves against."""
    for rel in (Path(_PROBE_MODULE).parent, Path("frontend/src/__tests__"), Path(_PARAM_SPEC_MODULE).parent):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / _PROBE_MODULE).write_text(_PROBE_SOURCE, encoding="utf-8")
    (root / _EXPECTED_FAILURE_MODULE).write_text(_EXPECTED_FAILURE_SOURCE, encoding="utf-8")
    (root / _MODULE_SKIP_CALL_MODULE).write_text(_MODULE_SKIP_CALL_SOURCE, encoding="utf-8")
    (root / _MODULE_IMPORTORSKIP_MODULE).write_text(_MODULE_IMPORTORSKIP_SOURCE, encoding="utf-8")
    (root / _MARKED_MODULE).write_text(_MARKED_SOURCE, encoding="utf-8")
    (root / _LIST_MARKED_MODULE).write_text(_LIST_MARKED_SOURCE, encoding="utf-8")
    (root / _SPEC_MODULE).write_text(_SPEC_SOURCE, encoding="utf-8")
    (root / _DISABLED_SPEC_MODULE).write_text(_DISABLED_SPEC_SOURCE, encoding="utf-8")
    (root / _PARAM_SPEC_MODULE).write_text(_PARAM_SPEC_SOURCE, encoding="utf-8")
    return root


def _changed(*extra: str) -> list[str]:
    """The changed-file list a typical product PR carries."""
    return [_PRODUCT_FILE, *extra]


def _marker_evaluate(root: Path, body: str, changed: list[str]) -> int:
    """Run the gate and return its exit code."""
    return _module.evaluate(body, changed, root)


# --- marker parsing ---------------------------------------------------------


def test_marker_refs_reads_a_valid_marker():
    refs, malformed = _module.marker_refs(f"Proves: {_PROBE_MODULE}::test_runs")
    assert refs == [f"{_PROBE_MODULE}::test_runs"]
    assert not malformed


def test_marker_refs_tolerates_a_bullet_and_backticks():
    refs, malformed = _module.marker_refs(f"- Proves: `{_PROBE_MODULE}::test_runs`")
    assert refs == [f"{_PROBE_MODULE}::test_runs"]
    assert malformed == []


def test_marker_refs_reports_a_marker_naming_several_tests():
    refs, malformed = _module.marker_refs(f"Proves: {_PROBE_MODULE}::test_runs, {_PROBE_MODULE}::test_body_skipped")
    assert refs == []
    assert malformed == [f"Proves: {_PROBE_MODULE}::test_runs, {_PROBE_MODULE}::test_body_skipped (name one test per Proves: line)"]


def test_marker_inside_a_fenced_block_does_not_count():
    body = f"```\nProves: {_PROBE_MODULE}::test_runs\n```\n"
    assert _module.marker_refs(body) == ([], [])


def test_marker_inside_an_html_comment_does_not_count():
    body = f"<!--\nProves: {_PROBE_MODULE}::test_runs\n-->\n"
    assert _module.marker_refs(body) == ([], [])


def test_marker_refs_ignores_an_empty_marker():
    """A bare ``Proves:`` is ABSENT, not malformed.

    The shipped PR template carries exactly that placeholder line, so reading an
    empty marker as malformed failed every product PR that followed the template -
    including one that also filled in a valid marker further down.
    """
    assert _module.marker_refs("Proves:\n") == ([], []), "an empty marker must read as absent, not as malformed"

    refs, malformed = _module.marker_refs(f"Proves:   \nProves: `{_PROBE_MODULE}::test_runs`")
    assert refs == [f"{_PROBE_MODULE}::test_runs"], f"a filled-in marker beside the empty placeholder must still count, got {refs!r}"
    assert malformed == [], f"the empty placeholder must not be reported as malformed, got {malformed!r}"


def test_the_shipped_pr_template_does_not_trip_a_valid_marker(tmp_path: Path):
    """Following the shipped template must not fail the gate.

    Reads the REAL ``.github/PULL_REQUEST_TEMPLATE.md``, adds one valid marker the
    way a PR author would, and runs the gate end to end: the template's empty
    ``Proves:`` line used to make that body fail with "does not name exactly one
    test", which blocked every product PR that used the template.
    """
    root = _make_repo(tmp_path)
    template = (_REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(encoding="utf-8")
    body = f"{template}\nProves: {_PROBE_MODULE}::test_runs\n"

    assert _marker_evaluate(root, body, _changed(_PROBE_MODULE)) == 0


# --- the happy path and the missing-marker path ----------------------------


def test_a_valid_changed_proving_test_passes(tmp_path: Path):
    root = _make_repo(tmp_path)
    code = _marker_evaluate(root, f"Proves: {_PROBE_MODULE}::test_runs", _changed(_PROBE_MODULE))
    assert code == 0


def test_a_product_change_with_no_marker_fails(tmp_path: Path):
    root = _make_repo(tmp_path)
    code = _marker_evaluate(root, "No proving marker here.", [_PRODUCT_FILE])
    assert code == 1


def test_a_product_change_with_only_a_fenced_marker_fails(tmp_path: Path):
    root = _make_repo(tmp_path)
    body = f"```\nProves: {_PROBE_MODULE}::test_runs\n```\n"
    assert _marker_evaluate(root, body, _changed(_PROBE_MODULE)) == 1


def test_a_change_with_no_product_source_passes_without_a_marker(tmp_path: Path):
    root = _make_repo(tmp_path)
    code = _marker_evaluate(root, "docs only", ["docs/product-map/README.md"])
    assert code == 0


# --- the changed-module requirement ----------------------------------------


def test_a_proving_test_this_pr_does_not_change_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::test_runs", root, [_PRODUCT_FILE])
    assert problem is not None
    assert "does not change" in problem


# --- path confinement -------------------------------------------------------


def test_parent_traversal_in_a_test_path_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    ref = "backend/tests/../../../etc/passwd.py::test_runs"
    problem = _module.verify_ref(ref, root, [ref.partition("::")[0]])
    assert problem is not None
    assert "traversal" in problem


def test_an_absolute_test_path_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    module, problem = _module._resolve_test_module(f"/{_PROBE_MODULE}", root)
    assert module is None
    assert problem is not None
    assert "repo-relative" in problem


def test_a_test_outside_the_test_roots_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    module, problem = _module._resolve_test_module("backend/src/farna/test_sneaky.py", root)
    assert module is None
    assert problem is not None
    assert "not under" in problem


# --- skip / xfail detection at every pytest scope --------------------------


def test_a_function_level_skip_decorator_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::test_function_skipped", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "it is decorated with @pytest.mark.skip" in problem


def test_a_function_level_xfail_decorator_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::test_function_xfail", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "@pytest.mark.xfail" in problem


def test_a_skip_call_opening_the_body_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::test_body_skipped", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "pytest.skip()" in problem


def test_a_class_level_skip_decorator_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::TestSkippedGroup::test_member_of_skipped_class", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "its class is decorated with @pytest.mark.skip" in problem


def test_a_member_skip_decorator_inside_a_clean_class_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::TestGroup::test_member_skipped", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "@pytest.mark.skipif" in problem


def test_a_unittest_skip_decorator_is_rejected(tmp_path: Path):
    """The class-based suites spell it ``@unittest.skip``, not ``@pytest.mark``."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::TestUnittestSkipped::test_member_unittest_skip", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "it is decorated with @unittest.skip" in problem


def test_a_unittest_expected_failure_decorator_is_rejected(tmp_path: Path):
    """``@unittest.expectedFailure`` passes whether or not the fix exists."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_EXPECTED_FAILURE_MODULE}::TestExpectedFailure::test_known_broken", root, _changed(_EXPECTED_FAILURE_MODULE))
    assert problem is not None
    assert "it is decorated with @unittest.expectedFailure" in problem


def test_a_module_level_skip_call_or_importorskip_is_rejected(tmp_path: Path):
    """A module-scope skip/importorskip skips every test in the module."""
    root = _make_repo(tmp_path)
    skip_problem = _module.verify_ref(f"{_MODULE_SKIP_CALL_MODULE}::test_never_collected", root, _changed(_MODULE_SKIP_CALL_MODULE))
    importorskip_problem = _module.verify_ref(f"{_MODULE_IMPORTORSKIP_MODULE}::test_never_collected", root, _changed(_MODULE_IMPORTORSKIP_MODULE))
    assert skip_problem is not None
    assert "pytest.skip() at import time" in skip_problem
    assert importorskip_problem is not None
    assert "pytest.importorskip() at import time" in importorskip_problem


def test_a_class_body_pytestmark_is_rejected(tmp_path: Path):
    """A ``pytestmark`` assigned in the CLASS body skips every method of it."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::TestClassBodyMarked::test_member_of_class_body_pytestmark", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "its class sets pytestmark = pytest.mark.skip" in problem


def test_a_module_level_pytestmark_is_rejected(tmp_path: Path):
    """The real regression: ``pytestmark = pytest.mark.skipif(...)`` at module level."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_MARKED_MODULE}::test_module_level_skip", root, _changed(_MARKED_MODULE))
    assert problem is not None
    assert "its module sets pytestmark = pytest.mark.skipif" in problem


def test_a_module_level_pytestmark_list_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_LIST_MARKED_MODULE}::test_module_level_list_xfail", root, _changed(_LIST_MARKED_MODULE))
    assert problem is not None
    assert "pytestmark = pytest.mark.xfail" in problem


def test_a_clean_test_in_a_class_passes(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::TestGroup::test_plain_member", root, _changed(_PROBE_MODULE))
    assert problem is None


def test_a_class_member_requires_its_owner_in_the_node_id(tmp_path: Path):
    """A bare ``module.py::test_member`` must not resolve a class member.

    pytest collects ``TestGroup::test_plain_member``, not
    ``test_plain_member``. Searching class bodies when no owner is given made a
    node id pytest cannot collect resolve as proof.
    """
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::test_plain_member", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "not defined" in problem


# --- frontend spec refs -----------------------------------------------------


def test_a_frontend_spec_title_resolves(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_SPEC_MODULE}::stacks below sm", root, _changed(_SPEC_MODULE))
    assert problem is None


def test_an_unknown_frontend_spec_title_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_SPEC_MODULE}::never written", root, _changed(_SPEC_MODULE))
    assert problem is not None
    assert "not defined" in problem


def test_a_skipped_frontend_spec_title_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_SPEC_MODULE}::is paused for now", root, _changed(_SPEC_MODULE))
    assert problem is not None
    assert "skipped/fixme/todo" in problem


def test_a_test_inside_a_skipped_describe_block_is_rejected(tmp_path: Path):
    """A plain ``it(...)`` inside ``describe.skip(...)`` never runs either."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_DISABLED_SPEC_MODULE}::never runs in CI", root, _changed(_DISABLED_SPEC_MODULE))
    assert problem is not None
    assert "describe.skip" in problem


# --- parameterised (template-literal) spec titles (FAR-2835) ----------------
#
# The gate matches a declared title EXACTLY, placeholders and all: the named test
# must exist, and a substituted title is a string no test declares. What removes
# the friction is the error, which quotes the verbatim declared title to copy.


def test_a_substituted_parameterised_title_is_rejected_and_quotes_the_declared_title(tmp_path: Path):
    """The title a single run prints is NOT declared, so it is not proof."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::authenticated /settings/mcp has no violations (light theme)", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None, "a substituted title is not a declared title and must be rejected"
    assert "not defined" in problem
    assert "'authenticated ${path} has no violations (light theme)'" in problem, f"the error must quote the verbatim declared title, got {problem!r}"


def test_a_verbatim_parameterised_title_resolves(tmp_path: Path):
    """The template exactly as declared, placeholders included, is accepted."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::authenticated ${{path}} has no violations (light theme)", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is None, f"the verbatim template title must resolve, got {problem!r}"


def test_a_title_beginning_with_a_placeholder_resolves_only_verbatim(tmp_path: Path):
    """A whole-prefix placeholder matches its verbatim form and nothing else."""
    root = _make_repo(tmp_path)
    verbatim = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::${{pagePath}} has no WCAG AA violations when authenticated", root, _changed(_PARAM_SPEC_MODULE))
    filled = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::/admin has no WCAG AA violations when authenticated", root, _changed(_PARAM_SPEC_MODULE))
    assert verbatim is None, f"the verbatim declared title must resolve, got {verbatim!r}"
    assert filled is not None, "a filled-in title must not resolve against a declared placeholder"


def test_a_fabricated_prefix_does_not_resolve(tmp_path: Path):
    """Regression guard: no wildcard may invent a match for an unconstrained prefix."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(
        f"{_PARAM_SPEC_MODULE}::the entire admin console and every widget on it has no WCAG AA violations when authenticated",
        root,
        _changed(_PARAM_SPEC_MODULE),
    )
    assert problem is not None, "a fabricated prefix names no real test and must be rejected"
    assert "not defined" in problem


def test_an_absent_title_is_rejected_with_a_real_defined_title_as_suggestion(tmp_path: Path):
    """A near miss is still rejected, but the error names a runnable title to copy."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::authenticated /settings/mcp has no violations (dark theme)", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None
    assert "not defined" in problem
    assert "Did you mean:" in problem
    assert "'authenticated ${path} has no violations (light theme)'" in problem, f"suggestion must quote a real declared title, got {problem!r}"
    assert "(skipped:" not in problem, f"a runnable suggestion must not be annotated as skipped, got {problem!r}"


def test_an_unrelated_absent_title_keeps_the_plain_not_defined_message(tmp_path: Path):
    """No close match means no misleading suggestion - the message is unchanged."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::never written anywhere", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None
    assert "not defined" in problem
    assert "Did you mean:" not in problem, f"an unrelated title must not offer a misleading suggestion, got {problem!r}"


def test_a_suggestion_never_quotes_a_title_a_ref_cannot_express(tmp_path: Path):
    """A comma title can never be a Proves: ref, so it is never suggested.

    ``marker_refs`` reads a comma as "one test per Proves: line", so pasting a
    comma-containing title would fail with a DIFFERENT error. The nearest title
    here contains a comma and has no comma-free neighbour, so the gate must offer
    no suggestion rather than an unusable one.
    """
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::validates the payload schema", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None
    assert "not defined" in problem
    assert "Did you mean:" not in problem, f"a comma title is not pasteable and must not be suggested, got {problem!r}"


def test_a_suggestion_falls_back_to_a_pasteable_title_when_a_comma_one_is_closer(tmp_path: Path):
    """A close comma-free title is suggested; the comma neighbour never is."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::renders audit events with timestamp", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None
    assert "Did you mean:" in problem
    assert "'renders audit events with timestamp badges and actors'" in problem, f"the pasteable near title must be suggested, got {problem!r}"
    assert "badge, actor, target and summary" not in problem, f"a comma title must never be suggested, got {problem!r}"


def test_a_skipped_parameterised_title_is_rejected(tmp_path: Path):
    """A skipped title cannot prove anything, however it is spelled."""
    root = _make_repo(tmp_path)
    for ref_title in ("parameterised ${path} is parked for now", "parameterised ${path} is a known fixme"):
        problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::{ref_title}", root, _changed(_PARAM_SPEC_MODULE))
        assert problem is not None, f"{ref_title!r} must be rejected as unrunnable"
        assert "skipped/fixme/todo" in problem, f"{ref_title!r}: expected the skip reason in {problem!r}"


def test_the_suggestion_never_offers_a_skipped_title_as_a_bare_trap(tmp_path: Path):
    """When only an unrunnable title is close, the suggestion says so."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::parameterised ${{path}} is parked for longer", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None
    assert "Did you mean:" in problem
    assert "'parameterised ${path} is parked for now' (skipped: it is marked skipped/fixme/todo)" in problem, f"an unrunnable suggestion must be annotated, got {problem!r}"


def test_one_runnable_match_among_several_resolves(tmp_path: Path):
    """The skipped declaration comes first; the runnable one still wins.

    Ordering is load-bearing: the fixture declares ``test.skip(...)`` BEFORE the
    runnable ``test(...)`` of the same title, so a first-match implementation
    rejects the ref and only an any-runnable rule passes.
    """
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::shared ${{token}} case", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is None, f"a runnable match among several must resolve, got {problem!r}"


def test_a_title_with_regex_metacharacters_matches_only_exactly(tmp_path: Path):
    """Parentheses and a dot are just characters: no near-variant may resolve."""
    root = _make_repo(tmp_path)
    exact = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::renders (A) v1.0 badge", root, _changed(_PARAM_SPEC_MODULE))
    near = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::renders A v1x0 badge", root, _changed(_PARAM_SPEC_MODULE))
    assert exact is None, f"the exact title must resolve, got {exact!r}"
    assert near is not None, "a near-variant of a metacharacter title must not resolve"
    assert "not defined" in near


def test_a_pattern_in_the_ref_resolves_nothing(tmp_path: Path):
    """Matching is exact: a regex written in the ref matches no declared title."""
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PARAM_SPEC_MODULE}::renders .* badge", root, _changed(_PARAM_SPEC_MODULE))
    assert problem is not None, "a regex written in the ref must not match a declared title"
    assert "not defined" in problem


# --- a named test that does not exist --------------------------------------


def test_an_unknown_pytest_node_is_rejected(tmp_path: Path):
    root = _make_repo(tmp_path)
    problem = _module.verify_ref(f"{_PROBE_MODULE}::test_never_written", root, _changed(_PROBE_MODULE))
    assert problem is not None
    assert "not defined" in problem


# --- CLI input path confinement (FAR-2701: pythonsecurity:S8707) -----------


def test_read_input_path_accepts_a_file_in_the_temp_directory(tmp_path: Path):
    """CI hands the inputs in from ``/tmp``, outside the checkout."""
    probe = tmp_path / "pr-body.md"
    probe.write_text("Proves: x\n", encoding="utf-8")
    assert _module._sanitize_read_path(str(probe), "pr-body", _REPO_ROOT) == probe.resolve()


def test_read_input_path_accepts_a_file_in_the_repo(tmp_path: Path):
    probe = tmp_path / "body.md"
    probe.write_text("x", encoding="utf-8")
    assert _module._sanitize_read_path(str(probe), "pr-body", tmp_path) == probe.resolve()


def test_read_input_path_rejects_traversal_and_paths_outside_the_allowed_roots(tmp_path: Path):
    """``..``/``.`` segments and a leading ``-`` are refused before the read, and
    an absolute path outside the repo and the temp directory is refused after it
    resolves."""
    import pytest

    for bad in ("../secrets", "-x", "a/../b", "/etc/passwd", "C:\\Windows\\win.ini"):
        with pytest.raises(ValueError, match="invalid"):
            _module._sanitize_read_path(bad, "pr-body", tmp_path)


def test_main_reads_the_confined_inputs_it_is_given(tmp_path: Path):
    root = _make_repo(tmp_path)
    body = tmp_path / "body.md"
    body.write_text(f"Proves: {_PROBE_MODULE}::test_runs\n", encoding="utf-8")
    changed = tmp_path / "changed.txt"
    changed.write_text(f"{_PRODUCT_FILE}\n{_PROBE_MODULE}\n", encoding="utf-8")

    code = _module.main(["--pr-body", str(body), "--changed-files", str(changed), "--repo-root", str(root)])

    assert code == 0


def test_main_refuses_a_traversing_input_path(tmp_path: Path):
    code = _module.main(["--pr-body", "../body.md", "--changed-files", str(tmp_path / "changed.txt"), "--repo-root", str(tmp_path)])
    assert code == 2


# --- comment-only product diffs are not gated (FAR-3294) --------------------
#
# The gate lets a COMMENT-only product change pass WITHOUT a marker (comments
# never enter the AST, so no test can fail without such a change), while a real
# executable change - including a docstring edit, which a test may assert on -
# still requires the marker. The tests below drive the whole checker through a
# REAL scratch git repo: the base side is read at the merge-base and the head side
# from ``git show HEAD:<path>``, so every head change is COMMITTED. Each test also
# asserts the ``product_has_executable_change`` verdict.

_GIT = shutil.which("git") or "git"
_GIT_TIMEOUT_SECS = 60

_COMMENT_PRODUCT = "backend/src/farna/comment_only.py"
_EXECUTABLE_PRODUCT = "backend/src/farna/executable.py"
_VUE_PRODUCT = "frontend/src/components/CommentOnly.vue"
_TS_PRODUCT = "frontend/src/lib/comment_only.ts"
_UNSUPPORTED_PRODUCT = "frontend/src/lib/unsupported.css"
_ADDED_PRODUCT = "backend/src/farna/added.py"

_COMMENT_BASE = '''\
"""Module summary."""


def compute(value):
    # old note
    return value + 1
'''
_COMMENT_HEAD = '''\
"""Module summary."""


def compute(value):
    # new note with different wording
    return value + 1
'''
_DOCSTRING_BASE = '''\
"""Old module docstring."""


def compute(value):
    # note
    return value + 1
'''
_DOCSTRING_HEAD = '''\
"""New module docstring that a test asserts on."""


def compute(value):
    # note
    return value + 1
'''
_EXECUTABLE_BASE = "def compute(value):\n    return value + 1\n"
_EXECUTABLE_HEAD = "def compute(value):\n    return value + 2\n"

_VUE_BASE = """\
<template>
  <!-- old note -->
  <div>{{ value }}</div>
</template>
<script setup lang="ts">
const value = 1
</script>
"""
_VUE_HEAD = """\
<template>
  <!-- new note, different wording -->
  <div>{{ value }}</div>
</template>
<script setup lang="ts">
const value = 1
</script>
"""

_TS_BASE = "export const value = 1 // old note\n"
_TS_HEAD = "export const value = 1 // new note\n"
_TS_EXECUTABLE_HEAD = "export const value = 2 // new note\n"


def _git_env() -> dict[str, str]:
    """A scratch-repo git environment: no inherited hook context, fixed identity."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    return env


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(  # noqa: S603 - trusted fixed git args in a scratch repo
        [_GIT, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=_GIT_TIMEOUT_SECS,
    )
    return completed.stdout


def _commit_base(repo: Path, files: dict[str, str]) -> str:
    """Commit *files* as the base of a fresh repo; return the base commit SHA."""
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return _git(repo, "rev-parse", "HEAD").strip()


def _commit_change(repo: Path, files: dict[str, str]) -> str:
    """Commit *files* as a new head commit in an existing repo; return its SHA."""
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "head")
    return _git(repo, "rev-parse", "HEAD").strip()


def test_a_comment_only_product_diff_passes_and_names_the_reason(tmp_path: Path, capsys):
    """A comment-only change passes and prints the explicit reason."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_COMMENT_PRODUCT: _COMMENT_BASE})
    _commit_change(repo, {_COMMENT_PRODUCT: _COMMENT_HEAD})

    code = _module.evaluate("Comment only.", [_COMMENT_PRODUCT], repo, base_ref=base_ref)

    assert code == 0
    out = capsys.readouterr().out
    assert "no executable change in product source" in out
    assert "not gated" in out
    assert _module.product_has_executable_change(repo, base_ref, [_COMMENT_PRODUCT]) is False


def test_a_docstring_only_product_diff_still_requires_a_marker(tmp_path: Path):
    """A docstring edit is executable - it is runtime-observable via ``__doc__``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_COMMENT_PRODUCT: _DOCSTRING_BASE})
    _commit_change(repo, {_COMMENT_PRODUCT: _DOCSTRING_HEAD})

    code = _module.evaluate("No marker here.", [_COMMENT_PRODUCT], repo, base_ref=base_ref)

    assert code == 1
    assert _module.product_has_executable_change(repo, base_ref, [_COMMENT_PRODUCT]) is True


def test_a_function_docstring_change_is_executable():
    """Function docstrings are runtime-observable through ``__doc__`` and FastAPI."""
    base = 'def endpoint():\n    """Old description."""\n    return 1\n'
    head = 'def endpoint():\n    """New description."""\n    return 1\n'
    assert _module.executable_change(base, head, ".py") is True


def test_a_one_line_executable_change_still_requires_a_marker(tmp_path: Path):
    """A one-line executable edit must still fail with no marker (fail-closed)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_EXECUTABLE_PRODUCT: _EXECUTABLE_BASE})
    _commit_change(repo, {_EXECUTABLE_PRODUCT: _EXECUTABLE_HEAD})

    code = _module.evaluate("No marker here.", [_EXECUTABLE_PRODUCT], repo, base_ref=base_ref)

    assert code == 1
    assert _module.product_has_executable_change(repo, base_ref, [_EXECUTABLE_PRODUCT]) is True


def test_a_mixed_comment_and_executable_diff_still_requires_a_marker(tmp_path: Path):
    """One comment-only file plus one executable file must still require the marker."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_COMMENT_PRODUCT: _COMMENT_BASE, _EXECUTABLE_PRODUCT: _EXECUTABLE_BASE})
    _commit_change(repo, {_COMMENT_PRODUCT: _COMMENT_HEAD, _EXECUTABLE_PRODUCT: _EXECUTABLE_HEAD})
    changed = [_COMMENT_PRODUCT, _EXECUTABLE_PRODUCT]

    code = _module.evaluate("No marker here.", changed, repo, base_ref=base_ref)

    assert code == 1
    assert _module.product_has_executable_change(repo, base_ref, changed) is True


# --- frontend syntax-level comment handling -----------------------------------
#
# TypeScript, JavaScript and Vue comments are removed only outside quoted
# strings, regex literals and Vue attribute values. JSX/TSX (not JSX-aware),
# stylesheet formats and HTML remain fail-closed.


def test_a_typescript_comment_only_product_diff_passes_without_a_marker(tmp_path: Path):
    """A TypeScript comment-only edit is removed lexically, outside strings."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_TS_PRODUCT: _TS_BASE})
    _commit_change(repo, {_TS_PRODUCT: _TS_HEAD})

    code = _module.evaluate("No marker here.", [_TS_PRODUCT], repo, base_ref=base_ref)

    assert code == 0
    assert _module.product_has_executable_change(repo, base_ref, [_TS_PRODUCT]) is False


def test_a_typescript_executable_change_still_requires_a_marker(tmp_path: Path):
    """A TypeScript value change is retained by the lexical signature."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_TS_PRODUCT: _TS_BASE})
    _commit_change(repo, {_TS_PRODUCT: _TS_EXECUTABLE_HEAD})

    code = _module.evaluate("No marker here.", [_TS_PRODUCT], repo, base_ref=base_ref)

    assert code == 1
    assert _module.product_has_executable_change(repo, base_ref, [_TS_PRODUCT]) is True


def test_a_regex_literal_change_is_not_swallowed_as_a_comment():
    """Comment markers inside a regex literal stay executable data."""
    assert _module.executable_change("const re = /[/*]old/\n", "const re = /[/*]new/\n", ".ts") is True
    assert _module.executable_change("const re = /[//]old/\n", "const re = /[//]new/\n", ".ts") is True


def test_a_comment_next_to_a_regex_literal_is_still_stripped():
    """A real comment beside a regex literal is removed without touching the regex."""
    base = "const re = /[/*]old/ // old note\n"
    head = "const re = /[/*]old/ // new note\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_a_comment_only_change_on_a_line_with_division_is_stripped():
    """A single division slash must not pair with the following ``//`` comment."""
    base = "const x = obj.value / total // old note\n"
    head = "const x = obj.value / total // new note\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_a_regex_literal_after_division_is_not_swallowed():
    """``a / /[//]old/`` keeps the regex literal as executable data."""
    base = "const x = a / /[//]old/\n"
    head = "const x = a / /[//]new/\n"
    assert _module.executable_change(base, head, ".ts") is True
    base = "const x = a / /[/*]old/\n"
    head = "const x = a / /[/*]new/\n"
    assert _module.executable_change(base, head, ".ts") is True


def test_a_string_containing_a_slash_after_division_is_executable():
    """``a / "x/ // old"`` keeps the slash inside the string as executable data."""
    base = 'const s = a / "x/ // old"\n'
    head = 'const s = a / "x/ // new"\n'
    assert _module.executable_change(base, head, ".ts") is True


def test_a_regex_after_a_control_condition_is_not_swallowed():
    """A regex statement after ``if (...)`` stays executable data."""
    base = "if (ok) /[//]old/.test(value)\n"
    head = "if (ok) /[//]new/.test(value)\n"
    assert _module.executable_change(base, head, ".ts") is True


def test_a_regex_after_for_await_is_not_swallowed():
    """A regex literal after a ``for await (...)`` header stays executable data."""
    base = "async function f() {\n  for await (const x of y) /[//]old/.test(x)\n}\n"
    head = "async function f() {\n  for await (const x of y) /[//]new/.test(x)\n}\n"
    assert _module.executable_change(base, head, ".js") is True
    assert _module.executable_change(base, head, ".ts") is True
    base = "async function f() {\n  for await (const x of y) /[/*]old/.test(x)\n}\n"
    head = "async function f() {\n  for await (const x of y) /[/*]new/.test(x)\n}\n"
    assert _module.executable_change(base, head, ".js") is True
    assert _module.executable_change(base, head, ".ts") is True


def test_a_regex_after_export_default_is_not_swallowed():
    """A regex literal after ``export default`` stays executable data."""
    base = "export default /[//]old/\n"
    head = "export default /[//]new/\n"
    assert _module.executable_change(base, head, ".js") is True
    base = "export default /[/*]old/\n"
    head = "export default /[/*]new/\n"
    assert _module.executable_change(base, head, ".js") is True


def test_a_regex_after_a_spread_is_not_swallowed():
    """A regex literal after spread ``...`` stays executable data."""
    base = "const xs = [.../[//]old/]\n"
    head = "const xs = [.../[//]new/]\n"
    assert _module.executable_change(base, head, ".js") is True
    base = "const xs = [.../[/*]old/]\n"
    head = "const xs = [.../[/*]new/]\n"
    assert _module.executable_change(base, head, ".js") is True


def test_a_regex_after_extends_is_not_swallowed():
    """A regex literal after ``extends`` stays executable data."""
    base = "class A extends /[//]old/ {}\n"
    head = "class A extends /[//]new/ {}\n"
    assert _module.executable_change(base, head, ".js") is True
    base = "class A extends /[/*]old/ {}\n"
    head = "class A extends /[/*]new/ {}\n"
    assert _module.executable_change(base, head, ".js") is True


def test_a_regex_after_export_default_in_a_vue_script_is_not_swallowed():
    """A regex literal inside a Vue ``<script>`` stays executable data."""
    base = "<script>export default /[//]old/</script>"
    head = "<script>export default /[//]new/</script>"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<script>export default /[/*]old/</script>"
    head = "<script>export default /[/*]new/</script>"
    assert _module.executable_change(base, head, ".vue") is True


def test_asi_regex_statements_after_line_breaks_are_not_swallowed():
    """A regex statement after an ASI line break is never mistaken for division.

    ``var``/``let`` declarations, import/export-from declarations and labeled
    ``break``/``continue`` statements can end at a line break, so the following
    slash starts a regex literal. The previous token alone cannot distinguish
    that from division, so the lexer fails closed instead of stripping comment
    markers inside the regex.
    """
    cases = [
        ("var x\n/[//]old/.test(y)\n", "var x\n/[//]new/.test(y)\n", ".js"),
        ("let x\n/[/*]old/.test(y)\n", "let x\n/[/*]new/.test(y)\n", ".ts"),
        ("import x from 'y'\n/[//]old/.test(z)\n", "import x from 'y'\n/[//]new/.test(z)\n", ".js"),
        ("export { x } from 'y'\n/[/*]old/.test(z)\n", "export { x } from 'y'\n/[/*]new/.test(z)\n", ".ts"),
        (
            "outer: for (;;) {\n  break outer\n  /[//]old/\n}\n",
            "outer: for (;;) {\n  break outer\n  /[//]new/\n}\n",
            ".js",
        ),
        (
            "outer: for (;;) {\n  continue outer\n  /[/*]old/\n}\n",
            "outer: for (;;) {\n  continue outer\n  /[/*]new/\n}\n",
            ".ts",
        ),
        ("var x /*\n*/ /[//]old/\n", "var x /*\n*/ /[//]new/\n", ".js"),
    ]
    for base, head, suffix in cases:
        assert _module.executable_change(base, head, suffix) is True, base


def test_a_comment_only_change_after_a_var_declaration_is_still_stripped():
    """ASI fail-closing must not stop ordinary comments from being stripped."""
    base = "var x // old note\n"
    head = "var x // new note\n"
    assert _module.executable_change(base, head, ".js") is False


def test_line_comments_terminate_at_cr_and_unicode_line_separators():
    """A line comment ends at the earliest JavaScript line terminator.

    ``_comment_end`` must stop at CR, U+2028 and U+2029 as well as LF. If it
    only looks for ``\\n``, a CR-only file or a Unicode line separator lets a
    ``//`` comment swallow the executable code that follows it, so a real
    change compares equal after stripping and fails open.
    """
    for terminator, suffix in (("\r", ".js"), ("\r", ".ts"), ("\u2028", ".js"), ("\u2029", ".ts")):
        base = f"const a = 1 // note{terminator}const x = old{terminator}"
        head = f"const a = 1 // note{terminator}const x = new{terminator}"
        assert _module.executable_change(base, head, suffix) is True, terminator
        comment_only_base = f"const a = 1 // old note{terminator}const x = old{terminator}"
        comment_only_head = f"const a = 1 // new note{terminator}const x = old{terminator}"
        assert _module.executable_change(comment_only_base, comment_only_head, suffix) is False, terminator


def test_line_comments_in_a_vue_script_terminate_at_cr_and_unicode_line_separators():
    """A Vue ``<script>`` line comment ends at CR, U+2028 or U+2029 too."""
    for terminator in ("\r", "\u2028", "\u2029"):
        base = f"<script>const a = 1 // note{terminator}const x = old{terminator}</script>"
        head = f"<script>const a = 1 // note{terminator}const x = new{terminator}</script>"
        assert _module.executable_change(base, head, ".vue") is True, terminator
        comment_only_base = f"<script>const a = 1 // old note{terminator}const x = old{terminator}</script>"
        comment_only_head = f"<script>const a = 1 // new note{terminator}const x = old{terminator}</script>"
        assert _module.executable_change(comment_only_base, comment_only_head, ".vue") is False, terminator


def test_a_block_comment_does_not_merge_adjacent_tokens():
    """A block comment separates tokens instead of concatenating them."""
    base = "function f(){return/*c*/value}\n"
    head = "function f(){returnvalue}\n"
    assert _module.executable_change(base, head, ".js") is True
    base = "if (a) {} else/*c*/if (b) {}\n"
    head = "if (a) {} elseif (b) {}\n"
    assert _module.executable_change(base, head, ".js") is True


def test_nested_template_literal_changes_are_executable():
    """``//`` and ``/*`` inside nested template literals stay executable data."""
    base = "const u = `${useTls ? `https://old.example` : `http://old.example`}`\n"
    head = "const u = `${useTls ? `https://new.example` : `http://new.example`}`\n"
    assert _module.executable_change(base, head, ".ts") is True
    base = "const u = `${ok ? `a//old` : `b/*old*/`}`\n"
    head = "const u = `${ok ? `a//new` : `b/*new*/`}`\n"
    assert _module.executable_change(base, head, ".ts") is True


def test_a_comment_only_change_in_a_template_expression_is_stripped():
    """Comments in ``${...}`` are stripped while template text is preserved."""
    base = "const t = `v=${a + b /* old */}`\n"
    head = "const t = `v=${a + b /* new */}`\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_comments_inside_nested_braces_in_a_template_expression_are_stripped():
    """A ``}`` nested inside ``${...}`` must not end the template expression."""
    base = "const t = `v=${ {a: 1} /* old */ }`\n"
    head = "const t = `v=${ {a: 1} /* new */ }`\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_a_template_literal_with_an_escaped_backtick_is_preserved():
    """An escaped backtick does not end the template literal early."""
    base = "const t = `a\\`// old` // old note\n"
    head = "const t = `a\\`// old` // new note\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_a_comment_only_change_after_postfix_increment_is_stripped():
    """``++``/``--`` are value-ending, so a following slash stays division."""
    base = "let i = 0\ni++ // old note\n"
    head = "let i = 0\ni++ // new note\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_an_ambiguous_slash_after_a_block_fails_closed():
    """A slash after ``}`` is ambiguous (block vs object) and stays executable."""
    base = "const x = {a: 1} / b // old note\n"
    head = "const x = {a: 1} / b // new note\n"
    assert _module.executable_change(base, head, ".ts") is True
    assert _module.executable_change("const x = {} / b\n", "const x = {} / c\n", ".ts") is True


def test_an_unterminated_template_literal_fails_closed():
    """An unterminated template literal or expression fails closed."""
    assert _module.executable_change("const t = `open // old\n", "const t = `open // new\n", ".ts") is True
    assert _module.executable_change("const t = `${a\n", "const t = `${b\n", ".ts") is True


def test_a_comment_only_change_after_an_unmatched_paren_is_stripped():
    """Malformed source with an unmatched ``)`` still lexes without raising."""
    base = ") // old note\n"
    head = ") // new note\n"
    assert _module.executable_change(base, head, ".ts") is False


def test_a_jsx_text_change_is_treated_as_executable():
    """``.jsx`` and ``.tsx`` fail closed: the JavaScript lexer is not JSX-aware."""
    base = "export const C = () => <div>price // old</div>\n"
    head = "export const C = () => <div>price // new</div>\n"
    assert _module.executable_change(base, head, ".jsx") is True
    assert _module.executable_change(base, head, ".tsx") is True


def test_a_jsx_comment_only_change_is_treated_as_executable():
    """A comment-looking change inside JSX text cannot be stripped soundly."""
    base = "export const C = () => <div>price /* old */</div>\n"
    head = "export const C = () => <div>price /* new */</div>\n"
    assert _module.executable_change(base, head, ".jsx") is True
    assert _module.executable_change(base, head, ".tsx") is True


def test_a_vue_comment_only_change_passes_without_a_marker(tmp_path: Path):
    """Vue template comments are recognized without stripping quoted attributes.

    The HTML comment is removed at template level, while the embedded script is
    scanned lexically. A comment-looking string therefore remains executable.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_VUE_PRODUCT: _VUE_BASE})
    _commit_change(repo, {_VUE_PRODUCT: _VUE_HEAD})

    code = _module.evaluate("HTML comment only.", [_VUE_PRODUCT], repo, base_ref=base_ref)

    assert code == 0
    assert _module.product_has_executable_change(repo, base_ref, [_VUE_PRODUCT]) is False


def test_a_vue_comment_only_change_is_treated_as_executable():
    """A Vue comment-only diff that cannot be stripped soundly stays executable.

    CSS comments inside ``<style>`` are raw text (not parsed as comments), so a
    comment-only change there remains executable rather than being swallowed.
    """
    base = "<template><style>/* old */ .a { color: red; }</style></template>"
    head = "<template><style>/* new */ .a { color: red; }</style></template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_change_inside_a_template_literal_is_executable():
    """A change inside a comment-looking template literal is a real, executable edit.

    The Vue scanner preserves quoted attribute values, so the change remains
    executable rather than being mistaken for an HTML comment.
    """
    base = '<template><div :title="`<!--v1-->`" /></template>'
    head = '<template><div :title="`<!--v2-->`" /></template>'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_nested_template_literal_in_mustache_stays_executable():
    """A nested template literal inside ``{{ ... }}`` is JavaScript, not template text.

    The outer backtick used to close at the nested one, so ``<!--old-->`` was
    stripped as an HTML comment and an executable change compared equal.
    """
    base = "<template>{{ `${ok ? `<!--old-->` : `y`}` }}</template>"
    head = "<template>{{ `${ok ? `<!--new-->` : `y`}` }}</template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_regex_in_mustache_does_not_hide_later_changes():
    """A regex containing ``<!--`` inside ``{{ ... }}`` must not strip to EOF.

    The template scanner used to see the regex's ``<!--`` as an HTML comment
    opener and discard the rest of the file, hiding a later executable change.
    """
    base = "<template>{{ /<!--/.test(a) }}</template>\n<script setup>\nconst value = 1\n</script>"
    head = "<template>{{ /<!--/.test(a) }}</template>\n<script setup>\nconst value = 2\n</script>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_self_closing_script_tag_does_not_scan_the_rest_of_the_sfc():
    """Template text after ``<script ... />`` is markup, not JavaScript.

    A missing ``</script>`` made the scanner read the rest as JavaScript and
    strip ``//old`` as a line comment, so an executable template change compared
    equal.
    """
    base = '<template><script src="x" /><p>https://old</p></template>'
    head = '<template><script src="x" /><p>https://new</p></template>'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_with_an_ambiguous_slash_fails_closed():
    """A script block the JavaScript lexer cannot scan soundly fails closed."""
    base = "<script>const x = {a: 1} / b // old</script>"
    head = "<script>const x = {a: 1} / b // new</script>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_without_a_closing_tag_still_compares():
    """A missing ``</script>`` still scans to end of file and strips comments."""
    base = "<script>const x = 1 // old\n"
    head = "<script>const x = 1 // new\n"
    assert _module.executable_change(base, head, ".vue") is False


def test_a_vue_self_closing_script_tag_does_not_scan_the_template_as_script():
    """A self-closing ``<script />`` is an empty block; the template is not JS."""
    base = '<script src="x" />\n<template><div>https://old</div></template>'
    head = '<script src="x" />\n<template><div>https://new</div></template>'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_mustache_double_nested_template_literal_change_is_executable():
    """A doubly nested template literal in a mustache keeps comment markers as data."""
    base = "<template>{{ `${ok ? `${tag}<!--old-->` : `y`}` }}</template>"
    head = "<template>{{ `${ok ? `${tag}<!--new-->` : `y`}` }}</template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_mustache_regex_with_an_html_comment_marker_is_executable():
    """A ``<!--`` inside a mustache regex does not discard the rest of the file."""
    base = "<template>{{ /<!--/.test(a) }}</template><p>old</p>"
    head = "<template>{{ /<!--/.test(a) }}</template><p>new</p>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_mustache_comment_only_change_is_stripped():
    """Comments inside a mustache expression are removed without touching code."""
    base = "<template>{{ a /* old */ }}</template>"
    head = "<template>{{ a /* new */ }}</template>"
    assert _module.executable_change(base, head, ".vue") is False


def test_a_vue_tag_whose_name_starts_with_script_is_not_a_script_block():
    """``<script-editor>`` is a component, not a script block; its text is data."""
    base = "<template><script-editor>a // old</script-editor></template>"
    head = "<template><script-editor>a // new</script-editor></template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_closing_tag_keeps_its_original_text():
    """A closing ``</SCRIPT>`` tag is preserved, not rewritten to lowercase."""
    base = "<script>const x = 1</SCRIPT>"
    head = "<script>const x = 1</script>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_open_tag_without_a_close_angle_fails_closed():
    """A malformed ``<script`` with no ``>`` is preserved and stays executable."""
    assert _module.executable_change("<script // old", "<script // new", ".vue") is True


def test_a_vue_script_open_tag_with_a_quoted_gt_keeps_markup_changes_executable():
    """A ``>`` inside a quoted attribute does not end the ``<script>`` tag early."""
    base = '<script title="x>/* old */">const value = 1</script>'
    head = '<script title="x>/* new */">const value = 1</script>'
    assert _module.executable_change(base, head, ".vue") is True
    base = '<script title="x>// old">const value = 1</script>'
    head = '<script title="x>// new">const value = 1</script>'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_open_tag_with_a_single_quoted_gt_keeps_markup_changes_executable():
    """A single-quoted attribute value may contain ``>`` without ending the tag."""
    base = "<script title='x>/* old */'>const value = 1</script>"
    head = "<script title='x>/* new */'>const value = 1</script>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_open_tag_with_an_unterminated_quote_fails_closed():
    """An unclosed attribute quote fails closed even when marker text differs."""
    base = '<script title="x>// old'
    head = '<script title="x>// new'
    assert _module.executable_change(base, head, ".vue") is True
    base = '<script title="x>/* old */'
    head = '<script title="x>/* new */'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_closing_tag_with_a_quoted_gt_keeps_markup_changes_executable():
    """A ``>`` inside a quoted attribute does not end the closing tag early."""
    base = '<script>const value = 1</script title="x>/* old */">'
    head = '<script>const value = 1</script title="x>/* new */">'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_script_closing_tag_with_an_unterminated_quote_stays_executable():
    """An unclosed quote on the closing tag keeps differing code executable."""
    base = '<script>const value = 1</script title="x>'
    head = '<script>const value = 2</script title="x>'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_textarea_rcdata_content_change_is_executable():
    """Comment-like and script-like text inside ``<textarea>`` is rendered text."""
    base = "<template><textarea><!-- old --></textarea></template>"
    head = "<template><textarea><!-- new --></textarea></template>"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<template><textarea><script>// old</script></textarea></template>"
    head = "<template><textarea><script>// new</script></textarea></template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_title_rcdata_content_change_is_executable():
    """Comment-like and script-like text inside ``<title>`` is rendered text."""
    base = "<template><title><!-- old --></title></template>"
    head = "<template><title><!-- new --></title></template>"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<template><title><script>// old</script></title></template>"
    head = "<template><title><script>// new</script></title></template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_vue_rcdata_elements_are_case_insensitive_and_skip_near_names():
    """``<TEXTAREA>`` matches (its close tag is found), while
    ``<textarea-editor>`` is ordinary markup whose HTML comments are stripped."""
    base = "<template><TEXTAREA>text</TEXTAREA><!-- old --></template>"
    head = "<template><TEXTAREA>text</TEXTAREA><!-- new --></template>"
    assert _module.executable_change(base, head, ".vue") is False
    base = "<template><TEXTAREA><!-- old --></TEXTAREA></template>"
    head = "<template><TEXTAREA><!-- new --></TEXTAREA></template>"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<template><textarea></textarea-editor><!-- old --></textarea></template>"
    head = "<template><textarea></textarea-editor><!-- new --></textarea></template>"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<template><textarea-editor><!-- old --></textarea-editor></template>"
    head = "<template><textarea-editor><!-- new --></textarea-editor></template>"
    assert _module.executable_change(base, head, ".vue") is False


def test_a_vue_style_block_content_is_preserved_verbatim():
    """CDO/CDC wrappers and CSS comments inside ``<style>`` are raw text.

    A ``<!--`` in CSS must not be treated as an HTML comment and stripped from
    both sides, which would hide a real CSS change (fail-open).
    """
    base = "<template><style><!-- .a { color: red; } --></style></template>"
    head = "<template><style><!-- .a { color: blue; } --></style></template>"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<template><style>/* <!-- */ .a { color: red; }</style></template>"
    head = "<template><style>/* <!-- */ .a { color: blue; }</style></template>"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_style_block_that_cannot_be_scanned_fails_closed():
    """An unterminated ``<style>`` block fails closed rather than guessing."""
    base = "<template><style><!-- old -->"
    head = "<template><style><!-- new -->"
    assert _module.executable_change(base, head, ".vue") is True


def test_a_vue_non_ascii_before_a_tag_close_does_not_skew_tag_detection():
    """A character whose lowercase expands (``İ``) must not shift a closing tag.

    ``_find_tag_close`` compared lowercase indices against the original string,
    so ``</script>`` after ``İ`` was missed and the executable ``const b`` change
    was swallowed as part of a line comment.
    """
    base = "<template><p>İstanbul</p></template>\n<script setup>\nconst a = 1 // old</script>const b = 1"
    head = "<template><p>İstanbul</p></template>\n<script setup>\nconst a = 1 // new</script>const b = 2"
    assert _module.executable_change(base, head, ".vue") is True


def test_vue_rcdata_tag_ends_are_quote_aware():
    """A quoted ``>`` in an opening or closing RCDATA tag does not end it early."""
    base = '<template><textarea title="x><!-- old -->">text</textarea></template>'
    head = '<template><textarea title="x><!-- new -->">text</textarea></template>'
    assert _module.executable_change(base, head, ".vue") is True
    base = '<template><title><!-- old --></title title="x><!-- old -->"></template>'
    head = '<template><title><!-- new --></title title="x><!-- new -->"></template>'
    assert _module.executable_change(base, head, ".vue") is True


def test_vue_rcdata_with_an_unterminated_tag_fails_closed():
    """A missing or unclosed RCDATA tag end fails closed rather than guessing."""
    base = "<template><textarea><!-- old -->"
    head = "<template><textarea><!-- new -->"
    assert _module.executable_change(base, head, ".vue") is True
    base = "<template><title>// old"
    head = "<template><title>// new"
    assert _module.executable_change(base, head, ".vue") is True
    base = '<template><textarea title="unterminated><!-- old -->'
    head = '<template><textarea title="unterminated><!-- new -->'
    assert _module.executable_change(base, head, ".vue") is True
    base = '<template><title><!-- old --></title title="x>'
    head = '<template><title><!-- new --></title title="x>'
    assert _module.executable_change(base, head, ".vue") is True


def test_a_css_change_inside_a_content_string_is_executable():
    """A change inside a ``content`` string that looks like a CSS comment is real.

    The old text-level strip removed ``/* v1 */``/``/* v2 */`` and misread the edit
    as comment-only (a fail-open). ``.css`` now fails closed, so it stays executable.
    """
    base = '.x{content:"/* v1 */";}'
    head = '.x{content:"/* v2 */";}'
    assert _module.executable_change(base, head, ".css") is True


def test_an_html_comment_only_change_is_treated_as_executable():
    """Unsupported ``.html`` stays fail-closed: the marker remains required."""
    base = "<p>old</p><!-- old note -->"
    head = "<p>old</p><!-- new note -->"
    assert _module.executable_change(base, head, ".html") is True


def test_an_unsupported_product_file_type_is_treated_as_executable(tmp_path: Path):
    """A file type with no safe comment strip stays executable (the marker stands)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_UNSUPPORTED_PRODUCT: _TS_BASE})
    _commit_change(repo, {_UNSUPPORTED_PRODUCT: _TS_HEAD})

    code = _module.evaluate("No marker here.", [_UNSUPPORTED_PRODUCT], repo, base_ref=base_ref)

    assert code == 1
    assert _module.product_has_executable_change(repo, base_ref, [_UNSUPPORTED_PRODUCT]) is True


def test_a_product_file_absent_from_the_base_is_treated_as_executable(tmp_path: Path):
    """A newly added product file has no base side, so it counts as executable."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {"README.md": "base\n"})
    _commit_change(repo, {_ADDED_PRODUCT: _EXECUTABLE_HEAD})

    assert _module.product_has_executable_change(repo, base_ref, [_ADDED_PRODUCT]) is True


# --- the base is read at the merge-base, guarded, and from git, not the tree -


def test_a_stale_base_reads_the_merge_base_not_the_base_branch_tip(tmp_path: Path):
    """A comment-only PR on a stale branch is classified against the merge-base.

    ``git diff <base>...HEAD`` compares HEAD against the merge-base. If the base
    side were read at the base-branch TIP instead, a later executable change to
    the same file on the base branch would be misread as this PR's diff.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _commit_base(repo, {_COMMENT_PRODUCT: _COMMENT_BASE})
    _git(repo, "checkout", "-b", "feature")
    _commit_change(repo, {_COMMENT_PRODUCT: _COMMENT_HEAD})
    _git(repo, "checkout", "main")
    (repo / _COMMENT_PRODUCT).write_text(_EXECUTABLE_HEAD, encoding="utf-8")
    _git(repo, "commit", "-am", "executable change on main")
    base_tip = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "feature")

    # Reading the tip would misclassify the diff; reading the merge-base does not.
    assert _module.executable_change(_EXECUTABLE_HEAD, _COMMENT_HEAD, ".py") is True
    assert _module.product_has_executable_change(repo, base_tip, [_COMMENT_PRODUCT]) is False


def test_an_option_like_base_ref_fails_closed(tmp_path: Path):
    """A ``--base-ref`` beginning with ``-`` is rejected before it reaches git."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _commit_base(repo, {_COMMENT_PRODUCT: _COMMENT_BASE})
    _commit_change(repo, {_COMMENT_PRODUCT: _COMMENT_HEAD})

    assert _module.product_has_executable_change(repo, "--all", [_COMMENT_PRODUCT]) is True


def test_the_head_side_is_read_from_the_commit_not_the_working_tree(tmp_path: Path):
    """The head side is ``git show HEAD`` - an uncommitted edit must not count."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_EXECUTABLE_PRODUCT: _EXECUTABLE_BASE})
    # An UNCOMMITTED working-tree rewrite would look executable if it were read.
    (repo / _EXECUTABLE_PRODUCT).write_text(_COMMENT_HEAD, encoding="utf-8")

    assert _module.executable_change(_EXECUTABLE_BASE, _COMMENT_HEAD, ".py") is True
    assert _module.product_has_executable_change(repo, base_ref, [_EXECUTABLE_PRODUCT]) is False


def test_a_non_utf8_product_file_fails_closed(tmp_path: Path):
    """A non-UTF-8 blob is unreadable, so the comparison fails closed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / _EXECUTABLE_PRODUCT
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\x00def compute():\n    return 1\n")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base_ref = _git(repo, "rev-parse", "HEAD").strip()

    assert _module.product_has_executable_change(repo, base_ref, [_EXECUTABLE_PRODUCT]) is True


# --- the exemption is fail-closed when the base side cannot be read ---------


def test_an_unreadable_base_fails_closed(tmp_path: Path, monkeypatch):
    """When git is unavailable the comparison fails closed (marker still required)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    base_ref = _commit_base(repo, {_COMMENT_PRODUCT: _COMMENT_BASE})
    _commit_change(repo, {_COMMENT_PRODUCT: _COMMENT_HEAD})

    def _boom(*_args, **_kwargs):
        raise OSError("git is not available")

    monkeypatch.setattr(_module.subprocess, "run", _boom)

    assert _module.product_has_executable_change(repo, base_ref, [_COMMENT_PRODUCT]) is True


def test_the_exemption_does_not_apply_without_a_base_ref(tmp_path: Path):
    """No base ref means no comparison, so a product change is still gated."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / _COMMENT_PRODUCT).parent.mkdir(parents=True, exist_ok=True)
    (repo / _COMMENT_PRODUCT).write_text(_COMMENT_HEAD, encoding="utf-8")

    assert _module.product_has_executable_change(repo, None, [_COMMENT_PRODUCT]) is True
