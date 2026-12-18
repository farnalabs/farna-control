"""Unit tests for scripts/run_diff_mutation.py (FAR-2706).

The harness exists because coverage measures that a line RUNS, not that a test
CHECKS it. It must be trustworthy in exactly four places, so each is pinned
here independently:

1. git diff -> changed lines (including the fail-closed branches);
2. changed lines -> enclosing functions (mutmut's own walk: module body, class
   bodies, nested functions belong to their enclosing function);
3. function -> mutmut mutant key prefix (module-level vs method mangling, and
   ``__init__.py`` module naming);
4. survived mutant -> "new survivor" (only inside the gated functions, minus
   the reviewed baseline).

The mutmut constants this module pins (the class-name separator, the
exit-code/status table, the mangled-key format) are asserted against the real
installed mutmut, so a dependency bump that changes them fails here rather than
silently blinding the gate.

The end-to-end block builds a throwaway repository so the real plan builder,
surface loader and baseline reader run together, while mutmut itself is
replaced by a fake runner (the harness must be correct even when mutmut is not
installed, and a real mutation run does not belong in the unit suite).
"""

from __future__ import annotations

import fnmatch
import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_diff_mutation.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_diff_mutation.py)")

REPO_ROOT = script_path.parent.parent

_loader = SourceFileLoader("run_diff_mutation", str(script_path))
mod = module_from_spec(spec_from_loader("run_diff_mutation", _loader))
sys.modules[_loader.name] = mod
_loader.exec_module(mod)

SRC = "backend/src/farna/core/graph_validator/rules.py"
MODULE = "farna.core.graph_validator.rules"


def _diff(*hunks: str, path: str = SRC) -> str:
    return "diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunks}\n".format(path=path, hunks="\n".join(hunks))


def _scope(qualname: str, start: int, end: int, *, module: str = MODULE, eligible: bool = True) -> mod.FunctionScope:
    return mod.FunctionScope(module=module, qualname=qualname, start=start, end=end, mutmut_eligible=eligible)


# ---------------------------------------------------------------------------
# 1. Diff parsing
# ---------------------------------------------------------------------------
def test_parse_diff_reads_added_line_ranges_per_file():
    parsed = mod.parse_diff(_diff("@@ -10,0 +11,3 @@"))

    assert parsed == {SRC: frozenset({11, 12, 13})}


def test_parse_diff_reads_two_files_and_several_hunks():
    text = _diff("@@ -1,2 +1,2 @@") + "diff --git a/other.py b/other.py\n--- a/other.py\n+++ b/other.py\n@@ -5 +6,2 @@\n"

    parsed = mod.parse_diff(text)

    assert parsed[SRC] == frozenset({1, 2})
    assert parsed["other.py"] == frozenset({6, 7})


def test_parse_diff_counts_an_omitted_count_as_one_line():
    assert mod.parse_diff(_diff("@@ -3 +4 @@")) == {SRC: frozenset({4})}


def test_parse_diff_attributes_a_pure_deletion_to_the_line_it_sits_before():
    assert mod.parse_diff(_diff("@@ -20,3 +19,0 @@")) == {SRC: frozenset({19})}


def test_parse_diff_clamps_a_deletion_at_the_start_of_file_to_line_one():
    assert mod.parse_diff(_diff("@@ -1,2 +0,0 @@")) == {SRC: frozenset({1})}


def test_parse_diff_ignores_a_deleted_file():
    text = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ /dev/null\n@@ -1,4 +0,0 @@\n"

    assert not mod.parse_diff(text)


def test_parse_diff_accepts_empty_output():
    assert not mod.parse_diff("")


@pytest.mark.parametrize("header", ["@@ -1,2 3,4 @@", "@@ nonsense @@", "@@ -x +1 @@"])
def test_parse_diff_fails_closed_on_an_unparsable_hunk_header(header):
    with pytest.raises(mod.DiffParseError, match="unparsable hunk header"):
        mod.parse_diff(_diff(header))


def test_parse_diff_fails_closed_on_a_hunk_before_a_usable_file_header():
    with pytest.raises(mod.DiffParseError, match="hunk header before"):
        mod.parse_diff("diff --git a/x b/x\n@@ -1 +1 @@\n")


def test_parse_diff_fails_closed_on_content_that_is_not_a_diff():
    with pytest.raises(mod.DiffParseError, match="no 'diff --git' header"):
        mod.parse_diff("fatal: bad revision 'origin/main'\n")


def test_parse_diff_fails_closed_on_an_unparsable_plus_header():
    with pytest.raises(mod.DiffParseError, match=r"unparsable \+\+\+ header"):
        mod.parse_diff("diff --git a/x b/x\n+++ \n@@ -1 +1 @@\n")


# ---------------------------------------------------------------------------
# 2. Module naming and AST -> scopes
# ---------------------------------------------------------------------------
def test_module_name_for_path_strips_backend_and_src():
    assert mod.module_name_for_path(SRC) == MODULE


def test_module_name_for_path_drops_the_package_suffix():
    assert mod.module_name_for_path("backend/src/farna/core/graph_validator/__init__.py") == "farna.core.graph_validator"


def test_module_name_for_path_accepts_windows_separators():
    assert mod.module_name_for_path("backend\\src\\farna\\db\\rls.py") == "farna.db.rls"


def test_module_name_for_path_rejects_a_non_python_file():
    with pytest.raises(ValueError, match="not a python source path"):
        mod.module_name_for_path("backend/src/farna/core/README.md")


SAMPLE = """\
import os


def free(a, b):
    return a + b


class Outer:
    def method(self):
        def nested():
            return 1

        return nested()


    class Inner:
        def deep(self):
            return 2

    @property
    def prop(self):
        return 3

    @staticmethod
    def helper():
        return 4
"""

#: 1-based line number of ``return 3``, the body of the decorated property above.
PROP_BODY_LINE = 22


def test_function_scopes_collects_free_functions_and_direct_methods():
    scopes = {scope.qualname: scope for scope in mod.function_scopes(SAMPLE, MODULE)}

    assert set(scopes) == {"free", "Outer.method", "Outer.Inner.deep", "Outer.prop", "Outer.helper"}


def test_function_scopes_does_not_treat_a_nested_function_as_its_own_unit():
    # mutmut mutates a nested def as part of its enclosing function's trampoline.
    assert "nested" not in {scope.qualname for scope in mod.function_scopes(SAMPLE, MODULE)}


def test_function_scopes_marks_decorated_functions_unmutatable_but_keeps_static_methods():
    scopes = {scope.qualname: scope for scope in mod.function_scopes(SAMPLE, MODULE)}

    assert scopes["Outer.prop"].mutmut_eligible is False
    assert scopes["Outer.helper"].mutmut_eligible is True
    assert scopes["free"].mutmut_eligible is True


def test_function_scopes_marks_a_nested_class_method_unmutatable():
    """mutmut never trampolines a nested-class member, so it can never be gated."""
    scopes = {scope.qualname: scope for scope in mod.function_scopes(SAMPLE, MODULE)}

    assert scopes["Outer.Inner.deep"].mutmut_eligible is False


def test_function_scopes_starts_at_the_decorator_so_a_decorator_edit_attributes_to_the_function():
    source = "@functools.lru_cache\ndef cached():\n    return 1\n"

    (scope,) = mod.function_scopes(source, MODULE)

    assert (scope.start, scope.end) == (1, 3)


def test_function_scopes_fails_closed_on_unparsable_source():
    with pytest.raises(ValueError, match="not valid Python"):
        mod.function_scopes("def broken(:\n", MODULE)


def test_affected_scopes_uses_inclusive_boundaries():
    scopes = [_scope("a", 10, 20), _scope("b", 22, 30)]

    assert [scope.qualname for scope in mod.affected_scopes(scopes, frozenset({10}))] == ["a"]
    assert [scope.qualname for scope in mod.affected_scopes(scopes, frozenset({20}))] == ["a"]
    assert [scope.qualname for scope in mod.affected_scopes(scopes, frozenset({21}))] == []
    assert [scope.qualname for scope in mod.affected_scopes(scopes, frozenset({22, 30}))] == ["b"]


def test_uncovered_lines_reports_changes_outside_every_function():
    scopes = [_scope("a", 10, 12)]

    assert mod.uncovered_lines(scopes, frozenset({5, 11, 12, 40})) == frozenset({5, 40})


# ---------------------------------------------------------------------------
# 3. Function -> mutant key prefix
# ---------------------------------------------------------------------------
def test_mutant_prefix_for_a_module_level_function():
    assert _scope("find_rules", 3, 9).mutant_prefix == f"{MODULE}.x_find_rules__mutmut_"


def test_mutant_prefix_for_a_method_carries_the_class_name():
    assert _scope("Validator.check", 3, 9).mutant_prefix == f"{MODULE}.x{mod.CLASS_NAME_SEPARATOR}Validator{mod.CLASS_NAME_SEPARATOR}check__mutmut_"


def test_mutant_prefix_for_a_nested_class_method_carries_the_dotted_class_path():
    prefix = _scope("Outer.Inner.deep", 3, 9).mutant_prefix

    assert prefix == f"{MODULE}.x{mod.CLASS_NAME_SEPARATOR}Outer.Inner{mod.CLASS_NAME_SEPARATOR}deep__mutmut_"


def test_module_wildcards_do_not_cross_into_a_submodule():
    patterns = mod.mutant_wildcards("farna.core.graph_validator")

    assert not any(fnmatch.fnmatch("farna.core.graph_validator.rules.x_find_rules__mutmut_1", pattern) for pattern in patterns)


def test_module_wildcards_match_own_functions_and_methods():
    patterns = mod.mutant_wildcards("farna.core.graph_validator")

    assert any(fnmatch.fnmatch("farna.core.graph_validator.x_find__mutmut_1", pattern) for pattern in patterns)
    assert any(fnmatch.fnmatch(f"farna.core.graph_validator.x{mod.CLASS_NAME_SEPARATOR}C{mod.CLASS_NAME_SEPARATOR}m__mutmut_1", pattern) for pattern in patterns)


def test_scope_wildcard_factory_limits_each_module_to_its_gated_functions():
    scopes = (
        _scope("find_rules", 1, 2, module="farna.core.graph_validator.rules"),
        _scope("Validator.check", 3, 4, module="farna.core.graph_validator"),
        _scope("Validator.other", 5, 6, module="farna.core.graph_validator"),
    )
    factory = mod.scope_wildcard_factory(scopes)

    assert factory("farna.core.graph_validator.rules") == [f"{MODULE}.x_find_rules__mutmut_*"]
    assert factory("farna.core.graph_validator") == sorted(
        [
            f"farna.core.graph_validator.x{mod.CLASS_NAME_SEPARATOR}Validator{mod.CLASS_NAME_SEPARATOR}check__mutmut_*",
            f"farna.core.graph_validator.x{mod.CLASS_NAME_SEPARATOR}Validator{mod.CLASS_NAME_SEPARATOR}other__mutmut_*",
        ]
    )
    assert factory("farna.db.rls") == []


# --- pinned against the real mutmut 3 installation -------------------------
#
# mutmut is not installed for every pure-logic run (it is absent on native
# Windows, where the harness itself still must be testable), so each of the five
# constant-pinning tests imports it itself and SKIPS without it. A module-level
# importorskip would skip the other 72 tests in this file instead.
def test_class_name_separator_matches_mutmut():
    templates = pytest.importorskip("mutmut.mutation.trampoline_templates")

    assert mod.CLASS_NAME_SEPARATOR == templates.CLASS_NAME_SEPARATOR


def test_mangled_names_match_mutmut():
    mutmut_format = pytest.importorskip("mutmut.utils.format_utils")

    assert _scope("find_rules", 1, 2).mangled == mutmut_format.make_mutant_key("find_rules")
    assert _scope("Outer.Inner.deep", 1, 2).mangled == mutmut_format.make_mutant_key("deep", "Outer.Inner")


def test_mutant_prefix_matches_a_name_mutmut_would_generate():
    mutmut_format = pytest.importorskip("mutmut.utils.format_utils")
    scope = _scope("Validator.check", 1, 2)
    mutant_name = mutmut_format.get_mutant_name(Path("src/farna/core/graph_validator/rules.py"), f"{scope.mangled}__mutmut_7")

    assert mutant_name.startswith(scope.mutant_prefix)


def test_exit_code_status_table_matches_mutmut():
    mutmut_stats = pytest.importorskip("mutmut.stats")

    assert dict(mod.EXIT_CODE_STATUS) == dict(mutmut_stats.status_by_exit_code)


def test_never_mutate_function_names_match_mutmut():
    """The eligibility mirror starts from this set; drift would gate nothing."""
    file_mutation = pytest.importorskip("mutmut.mutation.file_mutation")

    assert frozenset(file_mutation.NEVER_MUTATE_FUNCTION_NAMES) == mod.NEVER_MUTATE_FUNCTION_NAMES


def test_only_one_eligible_decorator_is_mutmut_eligible():
    """Mirror mutmut: exactly one bare ``staticmethod``/``classmethod``, else no mutant."""
    source = "class C:\n    @staticmethod\n    def one():\n        return 1\n\n    @staticmethod\n    @property\n    def two():\n        return 2\n\n    @staticmethod()\n    def three():\n        return 3\n"

    eligible = {scope.qualname: scope.mutmut_eligible for scope in mod.function_scopes(source, MODULE)}

    assert eligible == {"C.one": True, "C.two": False, "C.three": False}


# ---------------------------------------------------------------------------
# 4. Results -> new survivors
# ---------------------------------------------------------------------------
def test_read_mutant_statuses_uses_mutmut_meta_files(tmp_path):
    mutants = tmp_path / "mutants" / "src" / "farna"
    mutants.mkdir(parents=True)
    payload = {"exit_code_by_key": {f"{MODULE}.x_a__mutmut_1": 0, f"{MODULE}.x_a__mutmut_2": 1, f"{MODULE}.x_a__mutmut_3": 36}}
    (mutants / "rules.py.meta").write_text(json.dumps(payload), encoding="utf-8")

    statuses = mod.read_mutant_statuses(tmp_path / "mutants")

    assert statuses == {f"{MODULE}.x_a__mutmut_1": "survived", f"{MODULE}.x_a__mutmut_2": "killed", f"{MODULE}.x_a__mutmut_3": "timeout"}


def test_read_mutant_statuses_is_empty_for_a_missing_directory(tmp_path):
    assert not mod.read_mutant_statuses(tmp_path / "absent")


def test_read_mutant_statuses_fails_closed_on_unreadable_metadata(tmp_path):
    mutants = tmp_path / "mutants"
    mutants.mkdir()
    (mutants / "x.py.meta").write_text("not json", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable mutant metadata"):
        mod.read_mutant_statuses(mutants)


def test_new_survivors_flags_a_survivor_inside_a_gated_function():
    statuses = {f"{MODULE}.x_a__mutmut_1": "survived"}

    assert mod.new_survivors(statuses, (f"{MODULE}.x_a__mutmut_",), frozenset()) == [f"{MODULE}.x_a__mutmut_1"]


def test_new_survivors_ignores_a_killed_mutant():
    statuses = {f"{MODULE}.x_a__mutmut_1": "killed"}

    assert not mod.new_survivors(statuses, (f"{MODULE}.x_a__mutmut_",), frozenset())


def test_new_survivors_ignores_a_survivor_outside_the_gated_functions():
    statuses = {f"{MODULE}.x_other__mutmut_1": "survived"}

    assert not mod.new_survivors(statuses, (f"{MODULE}.x_a__mutmut_",), frozenset())


def test_new_survivors_ignores_non_survivor_verdicts():
    statuses = {f"{MODULE}.x_a__mutmut_1": "timeout", f"{MODULE}.x_a__mutmut_2": "no tests", f"{MODULE}.x_a__mutmut_3": "survived"}

    assert mod.new_survivors(statuses, (f"{MODULE}.x_a__mutmut_",), frozenset()) == [f"{MODULE}.x_a__mutmut_3"]


def test_new_survivors_excludes_a_reviewed_baseline_entry():
    statuses = {f"{MODULE}.x_a__mutmut_1": "survived", f"{MODULE}.x_a__mutmut_2": "survived"}
    baseline = frozenset({f"{MODULE}.x_a__mutmut_1"})

    assert mod.new_survivors(statuses, (f"{MODULE}.x_a__mutmut_",), baseline) == [f"{MODULE}.x_a__mutmut_2"]


def test_new_survivors_excludes_a_reviewed_equivalent_but_keeps_a_new_survivor():
    """FAR-3174: a proven-equivalent survivor is exempt; a genuinely new one still fails."""
    equivalent = f"{MODULE}.x_a__mutmut_1"
    new = f"{MODULE}.x_a__mutmut_2"
    statuses = {equivalent: "survived", new: "survived"}

    survivors = mod.new_survivors(statuses, (f"{MODULE}.x_a__mutmut_",), frozenset(), frozenset({equivalent}))

    assert survivors == [new]


# ---------------------------------------------------------------------------
# 4b. Stale equivalent register (anti-rot, FAR-3174)
# ---------------------------------------------------------------------------
def test_stale_equivalents_flags_a_registered_mutant_no_longer_generated():
    prefix = f"{MODULE}.x_a__mutmut_"
    statuses = {f"{MODULE}.x_a__mutmut_2": "survived"}  # mutant 1 is gone

    stale = mod.stale_equivalents(statuses, (prefix,), frozenset({f"{MODULE}.x_a__mutmut_1"}))

    assert len(stale) == 1
    assert "no longer generated" in stale[0]


def test_stale_equivalents_accepts_a_registered_mutant_that_still_exists():
    prefix = f"{MODULE}.x_a__mutmut_"
    statuses = {f"{MODULE}.x_a__mutmut_1": "survived"}

    assert not mod.stale_equivalents(statuses, (prefix,), frozenset({f"{MODULE}.x_a__mutmut_1"}))


def test_stale_equivalents_flags_a_registered_mutant_that_is_now_killed():
    """A killed registered equivalent is an unnecessary exemption (anti-rot, FAR-3174)."""
    prefix = f"{MODULE}.x_a__mutmut_"
    statuses = {f"{MODULE}.x_a__mutmut_1": "killed"}

    stale = mod.stale_equivalents(statuses, (prefix,), frozenset({f"{MODULE}.x_a__mutmut_1"}))

    assert len(stale) == 1
    assert "not surviving" in stale[0]


def test_stale_equivalents_flags_a_registered_mutant_that_is_undecided():
    """An undecided registered equivalent is not a surviving exemption either."""
    prefix = f"{MODULE}.x_a__mutmut_"
    statuses = {f"{MODULE}.x_a__mutmut_1": "not checked"}

    stale = mod.stale_equivalents(statuses, (prefix,), frozenset({f"{MODULE}.x_a__mutmut_1"}))

    assert len(stale) == 1
    assert "not surviving" in stale[0]


def test_stale_equivalents_ignores_an_entry_outside_this_runs_gated_functions():
    """An entry for a function not measured here cannot be verified and must not false-fail."""
    statuses = {f"{MODULE}.x_other__mutmut_1": "survived"}

    assert not mod.stale_equivalents(statuses, (f"{MODULE}.x_a__mutmut_",), frozenset({f"{MODULE}.x_b__mutmut_9"}))


def test_kill_rate_excludes_mutants_that_never_had_a_test():
    statuses = {
        f"{MODULE}.x_a__mutmut_1": "killed",
        f"{MODULE}.x_a__mutmut_2": "survived",
        f"{MODULE}.x_a__mutmut_3": "timeout",
        f"{MODULE}.x_a__mutmut_4": "no tests",
        f"{MODULE}.x_a__mutmut_5": "skipped",
    }

    assert mod.kill_rate(statuses, (f"{MODULE}.x_a__mutmut_",)) == (1, 3)


def test_kill_rate_for_a_package_counts_its_submodules():
    statuses = {
        "farna.core.graph_validator.x_load__mutmut_1": "killed",
        "farna.core.graph_validator.mask_sentinel.x_find__mutmut_2": "survived",
        "farna.core.graph_validator.rules.x_check__mutmut_3": "killed",
        "farna.db.rls.x_other__mutmut_1": "killed",
    }

    assert mod.kill_rate(statuses, mod.module_subtree_prefixes("farna.core.graph_validator")) == (2, 3)


# --- the diff-mode verdict: at least one KILL, no undecided mutant ----------
def _verdict(statuses: dict[str, str], scope: mod.FunctionScope) -> mod.ScopeVerdict:
    (verdict,) = mod.scope_verdicts(statuses, (scope,))
    return verdict


def test_scope_verdict_is_clean_only_with_a_kill_and_no_undecided_mutant():
    scope = _scope("a", 1, 2)
    statuses = {f"{MODULE}.x_a__mutmut_1": "killed", f"{MODULE}.x_a__mutmut_2": "survived"}

    verdict = _verdict(statuses, scope)

    assert verdict.clean is True
    assert (verdict.mutants, verdict.killed, verdict.decided) == (2, 1, 2)


@pytest.mark.parametrize("undecided", ["no tests", "not checked", "timeout", "suspicious", "skipped", "segfault", "check was interrupted by user"])
def test_scope_verdict_is_inconclusive_on_any_undecided_mutant(undecided):
    """``no tests`` is a FAIL, never a pass: nothing noticed the change."""
    scope = _scope("a", 1, 2)
    statuses = {f"{MODULE}.x_a__mutmut_1": "killed", f"{MODULE}.x_a__mutmut_2": undecided}

    verdict = _verdict(statuses, scope)

    assert verdict.clean is False
    assert any(undecided in reason for reason in verdict.reasons)


def test_scope_verdict_is_inconclusive_when_every_mutant_has_no_tests():
    """The canonical new-function-without-a-test case must never be clean."""
    scope = _scope("a", 1, 2)
    statuses = {f"{MODULE}.x_a__mutmut_1": "no tests", f"{MODULE}.x_a__mutmut_2": "no tests"}

    verdict = _verdict(statuses, scope)

    assert verdict.clean is False
    assert not verdict.killed


def test_scope_verdict_is_inconclusive_when_the_function_resolved_to_zero_mutants():
    """A gated function mutmut generated nothing for was not measured at all."""
    verdict = _verdict({}, _scope("a", 1, 2))

    assert verdict.clean is False
    assert (verdict.mutants, verdict.killed) == (0, 0)
    assert any("no mutant" in reason for reason in verdict.reasons)


def test_scope_verdict_is_inconclusive_when_every_mutant_survived():
    statuses = {f"{MODULE}.x_a__mutmut_1": "survived", f"{MODULE}.x_a__mutmut_2": "survived"}

    verdict = _verdict(statuses, _scope("a", 1, 2))

    assert verdict.clean is False
    assert any("no mutant was killed" in reason for reason in verdict.reasons)


def test_scope_verdict_ignores_mutants_of_other_functions():
    scope = _scope("a", 1, 2)
    statuses = {f"{MODULE}.x_b__mutmut_1": "killed", f"{MODULE}.x_a__mutmut_1": "no tests"}

    verdict = _verdict(statuses, scope)

    assert (verdict.mutants, verdict.killed) == (1, 0)
    assert verdict.clean is False


def test_inconclusive_verdicts_keeps_only_the_unproved_functions():
    statuses = {"farna.a.x_a__mutmut_1": "killed", "farna.a.x_b__mutmut_1": "no tests"}
    verdicts = mod.scope_verdicts(statuses, (_scope("a", 1, 2, module="farna.a"), _scope("b", 3, 4, module="farna.a")))

    assert [verdict.scope.qualname for verdict in mod.inconclusive_verdicts(verdicts)] == ["b"]


def test_module_subtree_wildcard_matches_the_package_and_its_submodules():
    wildcard = mod.module_subtree_wildcards("farna.core.graph_validator")

    assert wildcard == ["farna.core.graph_validator.*"]
    assert fnmatch.fnmatch("farna.core.graph_validator.x_a__mutmut_1", wildcard[0])
    assert fnmatch.fnmatch("farna.core.graph_validator.mask_sentinel.x_a__mutmut_1", wildcard[0])
    assert not fnmatch.fnmatch("farna.db.rls.x_a__mutmut_1", wildcard[0])


# ---------------------------------------------------------------------------
# 5. Baseline loading / shrink-only key set
# ---------------------------------------------------------------------------
def _baseline_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "version": 1,
        "survivors": {
            f"{MODULE}.x_a__mutmut_1": {"ticket": "FAR-2706", "reviewed": "2026-11-29", "reason": "equivalent guard"},
        },
        "kill_rate": {"farna.db.rls": {"min_rate": 0.9, "ticket": "FAR-2706", "reviewed": "2026-11-29"}},
    }
    payload.update(overrides)
    return payload


def test_load_baseline_accepts_a_reviewed_entry():
    baseline = mod.load_baseline(json.dumps(_baseline_payload()))

    assert baseline.survivors == frozenset({f"{MODULE}.x_a__mutmut_1"})
    assert baseline.kill_rate == {"farna.db.rls": 0.9}


def test_load_baseline_rejects_a_bad_version():
    with pytest.raises(mod.BaselineError, match="version"):
        mod.load_baseline(json.dumps(_baseline_payload(version=2)))


def test_load_baseline_rejects_an_unreviewed_survivor():
    payload = _baseline_payload(survivors={f"{MODULE}.x_a__mutmut_1": {"reason": "no ticket"}})

    with pytest.raises(mod.BaselineError, match="needs a 'ticket'"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_an_invalid_review_date():
    payload = _baseline_payload(survivors={f"{MODULE}.x_a__mutmut_1": {"ticket": "FAR-2706", "reviewed": "2026-13-45"}})

    with pytest.raises(mod.BaselineError, match="invalid 'reviewed' date"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_a_key_that_is_not_a_mutant_name():
    payload = _baseline_payload(survivors={"farna.core.x": {"ticket": "FAR-2706", "reviewed": "2026-11-29"}})

    with pytest.raises(mod.BaselineError, match="not a mutmut mutant name"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_an_out_of_range_kill_rate():
    payload = _baseline_payload(kill_rate={"farna.db.rls": {"min_rate": 1.5, "ticket": "FAR-2706", "reviewed": "2026-11-29"}})

    with pytest.raises(mod.BaselineError, match="min_rate must be a number in"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_fails_closed_on_malformed_json():
    with pytest.raises(mod.BaselineError, match="not valid JSON"):
        mod.load_baseline("{")


def test_load_baseline_reads_the_equivalent_register():
    payload = _baseline_payload(equivalent_survivors={f"{MODULE}.x_a__mutmut_10": {"justification": "loop always overwrites the initial value", "owner": "FAR-3174", "reviewed": "2026-12-11"}})

    baseline = mod.load_baseline(json.dumps(payload))

    assert baseline.equivalents == frozenset({f"{MODULE}.x_a__mutmut_10"})


def test_load_baseline_defaults_the_equivalent_register_to_empty():
    baseline = mod.load_baseline(json.dumps(_baseline_payload()))

    assert not baseline.equivalents


def test_load_baseline_rejects_an_equivalent_without_justification():
    payload = _baseline_payload(equivalent_survivors={f"{MODULE}.x_a__mutmut_10": {"owner": "FAR-3174", "reviewed": "2026-12-11"}})

    with pytest.raises(mod.BaselineError, match="justification"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_an_equivalent_without_owner():
    payload = _baseline_payload(equivalent_survivors={f"{MODULE}.x_a__mutmut_10": {"justification": "equivalent", "reviewed": "2026-12-11"}})

    with pytest.raises(mod.BaselineError, match="owner"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_an_equivalent_without_reviewed_date():
    """The equivalent register honours ``reviewed`` exactly like a survivor entry."""
    payload = _baseline_payload(equivalent_survivors={f"{MODULE}.x_a__mutmut_10": {"justification": "equivalent", "owner": "FAR-3174"}})

    with pytest.raises(mod.BaselineError, match="reviewed"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_an_equivalent_with_an_invalid_reviewed_date():
    payload = _baseline_payload(equivalent_survivors={f"{MODULE}.x_a__mutmut_10": {"justification": "equivalent", "owner": "FAR-3174", "reviewed": "2026-13-45"}})

    with pytest.raises(mod.BaselineError, match="invalid 'reviewed' date"):
        mod.load_baseline(json.dumps(payload))


def test_load_baseline_rejects_an_equivalent_key_that_is_not_a_mutant_name():
    payload = _baseline_payload(equivalent_survivors={"farna.db.rls": {"justification": "equivalent", "owner": "FAR-3174", "reviewed": "2026-12-11"}})

    with pytest.raises(mod.BaselineError, match="not a mutmut mutant name"):
        mod.load_baseline(json.dumps(payload))


# ---------------------------------------------------------------------------
# 6. Plan building (surface filter, uncovered lines, unmutatable scopes)
# ---------------------------------------------------------------------------
def _write(repo: Path, relpath: str, text: str) -> None:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_build_plan_maps_a_changed_line_to_its_function(tmp_path):
    _write(tmp_path, SRC, SAMPLE)

    plan = mod.build_plan({SRC: frozenset({5})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert [(scope.qualname, scope.module) for scope in plan.scopes] == [("free", MODULE)]
    assert plan.modules == (MODULE,)
    assert not plan.uncovered_lines


def test_build_plan_reports_changed_lines_outside_any_function(tmp_path):
    _write(tmp_path, SRC, SAMPLE)

    plan = mod.build_plan({SRC: frozenset({1, 6})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert not plan.scopes
    assert not plan.modules
    assert plan.uncovered_lines[SRC] == frozenset({1, 6})
    assert plan.unmutatable_lines[SRC] == frozenset({1, 6})


def test_build_plan_keeps_changed_files_outside_the_mutmut_surface_as_reported_not_gated(tmp_path):
    _write(tmp_path, "backend/src/farna/api/routes/thing.py", "def handler():\n    return 1\n")

    plan = mod.build_plan({"backend/src/farna/api/routes/thing.py": frozenset({2})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert not plan.scopes
    assert plan.outside_surface == ("backend/src/farna/api/routes/thing.py",)


def test_build_plan_ignores_non_python_and_out_of_tree_changes(tmp_path):
    _write(tmp_path, SRC, SAMPLE)

    plan = mod.build_plan({"frontend/src/x.ts": frozenset({1}), "backend/tests/unit/x.py": frozenset({1})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert not plan.changed
    assert not plan.outside_surface


def test_build_plan_reports_a_decorated_function_mutmut_cannot_mutate(tmp_path):
    _write(tmp_path, SRC, SAMPLE)

    plan = mod.build_plan({SRC: frozenset({PROP_BODY_LINE})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert not plan.scopes
    assert not plan.modules
    assert [(scope.qualname, scope.mutmut_eligible) for scope in plan.unmutatable] == [("Outer.prop", False)]


def test_build_plan_reports_nested_class_changes_as_unmutatable_not_gated(tmp_path):
    _write(tmp_path, SRC, SAMPLE)
    deep_body_line = next(line for line, text in enumerate(SAMPLE.splitlines(), start=1) if text.strip() == "return 2")

    plan = mod.build_plan({SRC: frozenset({deep_body_line})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert not plan.scopes
    assert not plan.modules
    assert [(scope.qualname, scope.mutmut_eligible) for scope in plan.unmutatable] == [("Outer.Inner.deep", False)]


def test_build_plan_reports_uncovered_lines_even_when_another_line_hits_a_function(tmp_path):
    _write(tmp_path, SRC, SAMPLE)

    plan = mod.build_plan({SRC: frozenset({1, 5})}, repo_root=tmp_path, surface=("src/farna/core/graph_validator/*",))

    assert [scope.qualname for scope in plan.scopes] == ["free"]
    assert plan.uncovered_lines[SRC] == frozenset({1})


# ---------------------------------------------------------------------------
# 6b. The mutable surface: only_mutate wins over the source_paths copy root
# ---------------------------------------------------------------------------
def _pyproject(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "pyproject.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_load_mutation_surface_prefers_only_mutate(tmp_path):
    path = _pyproject(tmp_path, '[tool.mutmut]\nsource_paths = ["src/farna/"]\nonly_mutate = ["src/farna/db/rls.py", "src/farna/core/graph_validator/*"]\n')

    assert mod.load_mutation_surface(path) == ("src/farna/core/graph_validator/*", "src/farna/db/rls.py")


def test_load_mutation_surface_falls_back_to_source_paths_as_subtree_patterns(tmp_path):
    path = _pyproject(tmp_path, '[tool.mutmut]\nsource_paths = ["src/farna/core/graph_validator/", "src/farna/db/rls.py"]\n')

    assert mod.load_mutation_surface(path) == ("src/farna/core/graph_validator/*", "src/farna/db/rls.py")


def test_load_mutation_surface_fails_closed_without_the_table(tmp_path):
    path = _pyproject(tmp_path, "[tool.other]\nx = 1\n")

    with pytest.raises(ValueError, match=r"no \[tool.mutmut\]"):
        mod.load_mutation_surface(path)


def test_load_mutation_surface_fails_closed_on_a_non_list(tmp_path):
    path = _pyproject(tmp_path, '[tool.mutmut]\nsource_paths = "src/farna/"\n')

    with pytest.raises(ValueError, match="must be a list of non-empty strings"):
        mod.load_mutation_surface(path)


def test_path_in_surface_matches_a_nested_module_but_not_outside_the_pattern():
    surface = ("src/farna/core/graph_validator/*",)

    assert mod.path_in_surface("backend/src/farna/core/graph_validator/rules.py", surface) is True
    assert mod.path_in_surface("backend/src/farna/core/license.py", surface) is False
    assert mod.path_in_surface("backend/tests/unit/x.py", surface) is False


# ---------------------------------------------------------------------------
# 7. End-to-end run_diff against a throwaway repository
# ---------------------------------------------------------------------------
class _Args:
    def __init__(self, **overrides: object) -> None:
        self.repo_root = str(REPO_ROOT)
        self.baseline = mod.DEFAULT_BASELINE
        self.base = "origin/main"
        self.budget_minutes = mod.DEFAULT_BUDGET_MINUTES
        self.json_out = None
        self.github_annotations = False
        self.blocking = False
        self.kill_rate = False
        self.modules = ""
        for key, value in overrides.items():
            setattr(self, key, value)


def _collect() -> tuple[list[str], object]:
    lines: list[str] = []

    def emit(message: str) -> None:
        lines.append(message)

    return lines, emit


def _synthetic_repo(tmp_path: Path) -> Path:
    """A repo with one mutated module, the mutmut surface, and a valid baseline."""
    repo = tmp_path / "repo"
    _write(repo, "backend/pyproject.toml", '[tool.mutmut]\nsource_paths = ["src/farna/"]\nonly_mutate = ["src/farna/core/graph_validator/*"]\n')
    _write(repo, SRC, SAMPLE)
    _write(
        repo,
        mod.DEFAULT_BASELINE,
        json.dumps({"version": 1, "survivors": {}, "kill_rate": {}}),
    )
    return repo


def _fake_run(modules: tuple[str, ...], **_: object) -> tuple[list[mod.MutmutRun], None]:
    return [mod.MutmutRun(modules=modules, returncode=0, matched_nothing=False, seconds=0.1)], None


FREE_PREFIX = f"{MODULE}.x_"
FREE_SURVIVOR = f"{MODULE}.x_free__mutmut_1"


def test_run_diff_requests_mutmut_only_for_the_gated_functions(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    captured: dict[str, object] = {}

    def fake_run(modules, *, backend_dir, deadline, emit, wildcard_factory):
        captured["modules"] = modules
        captured["wildcards"] = [wildcard for module in modules for wildcard in wildcard_factory(module)]
        return [mod.MutmutRun(modules=modules, returncode=0, matched_nothing=False, seconds=0.1)], None

    monkeypatch.setattr(mod, "_run_modules", fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "killed"})
    _lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_CLEAN
    assert captured["modules"] == (MODULE,)
    assert captured["wildcards"] == [f"{MODULE}.x_free__mutmut_*"]


def test_run_diff_rejects_a_budget_outside_the_pinned_range():
    lines, emit = _collect()

    assert mod.run_diff(_Args(budget_minutes=25), emit=emit) == mod.EXIT_CONFIG
    assert any("between 10 and 15" in line for line in lines)


def test_run_diff_fails_closed_when_the_diff_cannot_be_parsed(monkeypatch):
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: "fatal: bad revision\n")
    lines, emit = _collect()

    assert mod.run_diff(_Args(), emit=emit) == mod.EXIT_FAILED
    assert any("FAILED CLOSED" in line for line in lines)


def test_run_diff_reports_nothing_in_surface_as_not_applicable_not_a_pass(monkeypatch, tmp_path):
    """An empty diff measured nothing: it must be EXIT_NOT_APPLICABLE and SAY so.

    FAR-3201: a distinct non-zero exit code makes "measured nothing" machine-
    distinguishable from a clean pass, and the annotation is a WARNING (not a
    bare notice) so a reader of the check cannot mistake the green tick for a
    result.
    """
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: "")
    report = tmp_path / "report.json"
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo), json_out=str(report), github_annotations=True), emit=emit) == mod.EXIT_NOT_APPLICABLE
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert not payload["modules"]
    assert payload["disposition"] == "nothing-in-surface"
    assert payload["exit_code"] == mod.EXIT_NOT_APPLICABLE
    assert any("NOTHING IN SURFACE" in line for line in lines)
    assert any("measured nothing" in line for line in lines)
    assert any("::warning title=Mutation diff not applicable" in line for line in lines)


def test_run_diff_flags_in_surface_changes_outside_only_mutate_as_unmeasured(monkeypatch, tmp_path):
    """A green check over zero measured mutants must never read as a pass."""
    repo = _synthetic_repo(tmp_path)
    _write(repo, "backend/src/farna/api/routes/agents.py", "def handler():\n    return 1\n")
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -2,0 +2,1 @@", path="backend/src/farna/api/routes/agents.py"))
    report = tmp_path / "report.json"
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo), json_out=str(report)), emit=emit) == mod.EXIT_NOT_APPLICABLE
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["outside_surface"] == ["backend/src/farna/api/routes/agents.py"]
    assert payload["disposition"] == "nothing-in-surface"
    assert payload["exit_code"] == mod.EXIT_NOT_APPLICABLE
    assert any("NOT MEASURED by this gate" in line for line in lines)


def test_run_diff_fails_closed_when_an_in_surface_change_resolves_to_no_mutatable_function(monkeypatch, tmp_path):
    """Module-level lines are unmutatable: gating them would measure nothing."""
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -1,0 +1,1 @@"))
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_FAILED
    assert any("unmutatable" in line for line in lines)
    assert any("inconclusive, not clean" in line for line in lines)


def test_run_diff_never_gates_a_nested_class_method(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    deep_body_line = next(line for line, text in enumerate(SAMPLE.splitlines(), start=1) if text.strip() == "return 2")
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff(f"@@ -{deep_body_line},0 +{deep_body_line},1 @@"))
    report = tmp_path / "report.json"
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo), json_out=str(report)), emit=emit) == mod.EXIT_FAILED
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert not payload["gated_functions"]
    assert [entry["qualname"] for entry in payload["unmutatable_functions"]] == ["Outer.Inner.deep"]
    assert any("Outer.Inner.deep" in line and "unmutatable" in line for line in lines)


def test_run_diff_fails_when_a_changed_function_only_has_no_tests_mutants(monkeypatch, tmp_path):
    """mutmut exit 33 (``no tests``) for a changed function is a fail, not a pass."""
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "no tests", f"{FREE_PREFIX}free__mutmut_2": "no tests"})
    report = tmp_path / "report.json"
    lines, emit = _collect()

    exit_code = mod.run_diff(_Args(repo_root=str(repo), json_out=str(report), github_annotations=True), emit=emit)

    assert exit_code == mod.EXIT_FAILED
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["disposition"] == "inconclusive"
    assert not payload["new_survivors"]
    assert payload["gated_function_verdicts"][0]["clean"] is False
    assert any("INCONCLUSIVE" in line and "no tests" in line for line in lines)
    assert any("::warning title=Mutation diff inconclusive" in line for line in lines)


def test_run_diff_fails_when_every_mutant_is_only_not_checked(monkeypatch, tmp_path):
    """mutmut writes every generated key with ``None`` at generation time.

    An all-``not checked`` map is therefore NON-EMPTY, so an emptiness check
    alone passes a run that decided nothing. No decided status must fail closed.
    """
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "not checked", f"{FREE_PREFIX}free__mutmut_2": "not checked"})
    report = tmp_path / "report.json"
    lines, emit = _collect()

    exit_code = mod.run_diff(_Args(repo_root=str(repo), json_out=str(report)), emit=emit)

    assert exit_code == mod.EXIT_FAILED
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["mutants_in_scope"] == 2
    assert payload["decided_mutants_in_scope"] == 0
    assert payload["disposition"] == "inconclusive"
    assert any("not checked" in line for line in lines)


def test_run_diff_fails_when_a_changed_function_resolved_to_zero_mutants(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    # Statuses for an untouched function only: the gated one generated nothing.
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {f"{MODULE}.x_other__mutmut_1": "killed"})
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_FAILED
    assert any("generated no mutant for this function" in line for line in lines)


def test_run_diff_maps_a_real_diff_to_the_changed_function(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {f"{FREE_PREFIX}free__mutmut_2": "killed"})
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_CLEAN
    assert any(f"{MODULE}.free (lines 4-5) -> {FREE_PREFIX}free__mutmut_*" in line for line in lines)


def test_run_diff_fails_naming_a_synthetic_new_survivor(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "survived", f"{FREE_PREFIX}free__mutmut_2": "killed"})
    report = tmp_path / "report.json"
    lines, emit = _collect()

    exit_code = mod.run_diff(_Args(repo_root=str(repo), json_out=str(report), github_annotations=True), emit=emit)

    assert exit_code == mod.EXIT_FAILED
    assert any(FREE_SURVIVOR in line for line in lines)
    assert any("NEW SURVIVORS in changed functions: 1" in line for line in lines)
    assert any("::warning title=Mutation survivors" in line for line in lines)
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["new_survivors"] == [FREE_SURVIVOR]
    # The report says whether a failure blocks the merge, so a consumer of the
    # JSON can tell an advisory red from a blocking red.
    assert payload["blocking"] is False
    assert payload["disposition"] == "failed"


def test_run_diff_does_not_flag_a_survivor_outside_the_changed_function(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    # ``helper`` is untouched by the diff; its survivor is not this PR's problem.
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {f"{MODULE}.x_free__mutmut_2": "killed", f"{MODULE}.x{mod.CLASS_NAME_SEPARATOR}Outer{mod.CLASS_NAME_SEPARATOR}helper__mutmut_1": "survived"})
    _lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_CLEAN


def test_run_diff_annotates_as_error_when_blocking(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "survived", f"{FREE_PREFIX}free__mutmut_2": "killed"})
    lines, emit = _collect()

    mod.run_diff(_Args(repo_root=str(repo), github_annotations=True, blocking=True), emit=emit)

    assert any("::error title=Mutation survivors" in line for line in lines)


def test_run_diff_reports_blocking_true_under_a_blocking_run(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "survived", f"{FREE_PREFIX}free__mutmut_2": "killed"})
    report = tmp_path / "report.json"
    _lines, emit = _collect()

    mod.run_diff(_Args(repo_root=str(repo), json_out=str(report), blocking=True), emit=emit)

    assert json.loads(report.read_text(encoding="utf-8"))["blocking"] is True


def _baseline_allowing_the_free_survivor(repo: Path) -> None:
    _write(
        repo,
        mod.DEFAULT_BASELINE,
        json.dumps(
            {
                "version": 1,
                "survivors": {FREE_SURVIVOR: {"ticket": "FAR-2706", "reviewed": "2026-11-29", "reason": "equivalent"}},
                "kill_rate": {},
            }
        ),
    )


def test_run_diff_accepts_a_baselined_survivor_when_the_function_also_has_a_kill(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    _baseline_allowing_the_free_survivor(repo)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "survived", f"{FREE_PREFIX}free__mutmut_2": "killed"})
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_CLEAN
    assert any("(allowed) " + FREE_SURVIVOR in line for line in lines)


def test_run_diff_fails_when_the_only_mutant_is_a_baselined_survivor(monkeypatch, tmp_path):
    """A reviewed survivor is tolerated, but it is not proof the change is tested."""
    repo = _synthetic_repo(tmp_path)
    _baseline_allowing_the_free_survivor(repo)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "survived"})
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_FAILED
    assert any("no mutant was killed" in line for line in lines)


def _baseline_with_equivalent(repo: Path) -> None:
    """Register FREE_SURVIVOR as a proven-equivalent mutant in the repo baseline."""
    _write(
        repo,
        mod.DEFAULT_BASELINE,
        json.dumps(
            {
                "version": 1,
                "survivors": {},
                "equivalent_survivors": {
                    FREE_SURVIVOR: {
                        "justification": "no input distinguishes the mutant from the original",
                        "owner": "FAR-3174",
                        "reviewed": "2026-12-11",
                    }
                },
                "kill_rate": {},
            }
        ),
    )


def test_run_diff_exempts_a_registered_equivalent_survivor_end_to_end(monkeypatch, tmp_path):
    """FAR-3174: run_diff() must pass the equivalent register through to the gate.

    A function-level test of ``new_survivors`` cannot catch the pass-through being
    deleted from ``run_diff``, so this drives the whole path: a registered
    equivalent survives, the function also has a kill, and the run is clean with
    the mutant named in the report's ``equivalent_survivors_exempted``.
    """
    repo = _synthetic_repo(tmp_path)
    _baseline_with_equivalent(repo)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "survived", f"{FREE_PREFIX}free__mutmut_2": "killed"})
    report = tmp_path / "report.json"
    lines, emit = _collect()

    exit_code = mod.run_diff(_Args(repo_root=str(repo), json_out=str(report)), emit=emit)

    assert exit_code == mod.EXIT_CLEAN
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["equivalent_survivors_exempted"] == [FREE_SURVIVOR]
    assert not payload["new_survivors"]
    assert not payload["stale_equivalents"]
    assert payload["disposition"] == "measured"
    assert any("survivors exempted as proven equivalent: 1" in line for line in lines)


def test_run_diff_fails_when_a_registered_equivalent_is_now_killed(monkeypatch, tmp_path):
    """FAR-3174: a registered equivalent a test now kills is stale and must fail.

    The anti-rot half: the exemption only earns its place while the mutant
    survives a gated function. Driven end to end so deleting the run_diff
    pass-through of ``stale`` from the outcome would fail this test.
    """
    repo = _synthetic_repo(tmp_path)
    _baseline_with_equivalent(repo)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    # The registered equivalent is now KILLED - the exemption is no longer needed.
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {FREE_SURVIVOR: "killed", f"{FREE_PREFIX}free__mutmut_2": "killed"})
    report = tmp_path / "report.json"
    lines, emit = _collect()

    exit_code = mod.run_diff(_Args(repo_root=str(repo), json_out=str(report)), emit=emit)

    assert exit_code == mod.EXIT_FAILED
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert len(payload["stale_equivalents"]) == 1
    assert "not surviving" in payload["stale_equivalents"][0]
    assert payload["disposition"] == "inconclusive"
    assert any("STALE equivalent_survivors entries" in line for line in lines)
    assert any("not surviving" in line for line in lines)


def test_run_diff_treats_an_exhausted_budget_as_inconclusive(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", lambda modules, *, backend_dir, deadline, emit, **_: ([], "budget exhausted while running 'x'"))
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_BUDGET
    assert any("BUDGET" in line for line in lines)


def test_run_diff_fails_closed_when_mutmut_records_nothing(monkeypatch, tmp_path):
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: _diff("@@ -5,0 +5,1 @@"))
    monkeypatch.setattr(mod, "_run_modules", lambda modules, *, backend_dir, deadline, emit, **_: ([mod.MutmutRun(modules=modules, returncode=0, matched_nothing=True, seconds=0.1)], None))
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {})
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo)), emit=emit) == mod.EXIT_FAILED
    assert any("produced no mutant results" in line for line in lines)


# ---------------------------------------------------------------------------
# 8. Kill-rate mode
# ---------------------------------------------------------------------------
def test_run_kill_rate_fails_when_a_module_has_no_committed_floor(monkeypatch):
    monkeypatch.setattr(mod, "load_baseline", lambda text, *, source="baseline": mod.MutationBaseline(survivors=frozenset(), kill_rate={}))
    lines, emit = _collect()

    assert mod.run_kill_rate(_Args(kill_rate=True, modules="farna.db.rls"), emit=emit) == mod.EXIT_FAILED
    assert any("no reviewed kill-rate floor" in line for line in lines)


def test_run_kill_rate_rejects_a_module_outside_the_surface():
    lines, emit = _collect()

    assert mod.run_kill_rate(_Args(kill_rate=True, modules="farna.api.routes.agents"), emit=emit) == mod.EXIT_CONFIG
    assert any("outside [tool.mutmut] source_paths" in line for line in lines)


def test_run_kill_rate_passes_at_or_above_the_floor(monkeypatch):
    monkeypatch.setattr(mod, "load_baseline", lambda text, *, source="baseline": mod.MutationBaseline(survivors=frozenset(), kill_rate={"farna.db.rls": 0.5}))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {"farna.db.rls.x_a__mutmut_1": "killed", "farna.db.rls.x_a__mutmut_2": "survived"})
    lines, emit = _collect()

    assert mod.run_kill_rate(_Args(kill_rate=True, modules="farna.db.rls"), emit=emit) == mod.EXIT_CLEAN
    assert any("OK" in line for line in lines)


def test_run_kill_rate_fails_on_a_regression_against_the_floor(monkeypatch):
    monkeypatch.setattr(mod, "load_baseline", lambda text, *, source="baseline": mod.MutationBaseline(survivors=frozenset(), kill_rate={"farna.db.rls": 0.9}))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {"farna.db.rls.x_a__mutmut_1": "killed", "farna.db.rls.x_a__mutmut_2": "survived"})
    lines, emit = _collect()

    assert mod.run_kill_rate(_Args(kill_rate=True, modules="farna.db.rls", github_annotations=True), emit=emit) == mod.EXIT_FAILED
    assert any("REGRESSION" in line for line in lines)
    assert any("::error title=Mutation kill rate regressed" in line for line in lines)


def test_run_kill_rate_fails_closed_when_status_map_is_empty(monkeypatch):
    monkeypatch.setattr(mod, "load_baseline", lambda text, *, source="baseline": mod.MutationBaseline(survivors=frozenset(), kill_rate={"farna.db.rls": 0.5}))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {})
    lines, emit = _collect()

    assert mod.run_kill_rate(_Args(kill_rate=True, modules="farna.db.rls"), emit=emit) == mod.EXIT_FAILED
    assert any("no statuses" in line for line in lines)


def test_run_kill_rate_marks_a_zero_measured_module_inconclusive(monkeypatch):
    monkeypatch.setattr(mod, "load_baseline", lambda text, *, source="baseline": mod.MutationBaseline(survivors=frozenset(), kill_rate={"farna.db.rls": 0.5}))
    monkeypatch.setattr(mod, "_run_modules", _fake_run)
    monkeypatch.setattr(mod, "read_mutant_statuses", lambda mutants_dir: {"farna.core.license.x_a__mutmut_1": "killed"})
    lines, emit = _collect()

    assert mod.run_kill_rate(_Args(kill_rate=True, modules="farna.db.rls"), emit=emit) == mod.EXIT_FAILED
    assert any("| n/a |" in line and "INCONCLUSIVE" in line for line in lines)
    assert any("no measured mutants" in line for line in lines)


# ---------------------------------------------------------------------------
# 9. The committed baseline itself
# ---------------------------------------------------------------------------
def test_the_committed_baseline_parses():
    baseline_file = REPO_ROOT / mod.DEFAULT_BASELINE

    baseline = mod.load_baseline(baseline_file.read_text(encoding="utf-8"), source=str(baseline_file))

    assert "farna.db.rls" in baseline.kill_rate
    assert "farna.core.graph_validator" in baseline.kill_rate
    # FAR-3174: the committed reviewed-equivalent register parses and names the
    # provably-equivalent RLS mutant (id re-derived after FAR-3142's rewrite).
    assert "farna.db.rls.x__inject_from_mapper_classes__mutmut_4" in baseline.equivalents


# ---------------------------------------------------------------------------
# 10. Security: option-like refs are rejected and report paths are contained
# ---------------------------------------------------------------------------
def test_git_diff_rejects_an_option_like_base_revision():
    """A base ref that looks like a git option must be refused before git runs (S8705)."""
    with pytest.raises(RuntimeError, match="not a safe git revision name"):
        mod._git_diff("--output=/tmp/evil", repo_root=REPO_ROOT)


def test_git_diff_rejects_a_shell_metacharacter_base_revision():
    """A base ref with shell metacharacters is not a revision name (S8705)."""
    with pytest.raises(RuntimeError, match="not a safe git revision name"):
        mod._git_diff("HEAD; rm -rf /", repo_root=REPO_ROOT)


def test_git_diff_accepts_a_normal_revision():
    """A plain revision name is passed through to git and returns its stdout."""
    assert isinstance(mod._git_diff("HEAD", repo_root=REPO_ROOT), str)


def test_run_diff_refuses_a_report_path_outside_the_permitted_roots(monkeypatch, tmp_path):
    """A ``--json-out`` traversal is refused (fail closed), never written (S8707)."""
    repo = _synthetic_repo(tmp_path)
    monkeypatch.setattr(mod, "_git_diff", lambda base, *, repo_root: "")
    escaping = tmp_path.joinpath(*([".."] * 40), "etc", "passwd")
    lines, emit = _collect()

    assert mod.run_diff(_Args(repo_root=str(repo), json_out=str(escaping)), emit=emit) == mod.EXIT_FAILED
    assert any("FAILED CLOSED" in line for line in lines)
