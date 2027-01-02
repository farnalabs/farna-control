"""Unit tests for scripts/run_check_ratchet_baseline.py (FAR-2699).

The guard exists because a shrink-only ratchet is not a control if loosening it
still gets a branch green. It compares every enabled ratchet in the working tree
against the same file at the base revision and fails on whichever change makes
that ratchet LOOSER - which is not always "bigger":

* a baseline gains an entry, or a count goes up;
* a coverage floor goes DOWN;
* vulture's ``--min-confidence`` goes UP;
* ``TINY_DIFF_THRESHOLD`` goes UP;
* a lint ignore / mypy suppression / allowlist entry is added.

The tests pin BOTH directions for every ratchet in the registry, the fail-closed
branches (missing file, unparseable file, unknown mypy option polarity), the
baseline-introduced-here case, and the legacy ``--baseline`` counted mode. The
end-to-end block runs the real script as a subprocess against a throwaway git
repository, so the git-reading paths are exercised for real rather than mocked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest
import yaml

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_check_ratchet_baseline.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_check_ratchet_baseline.py)")

REPO_ROOT = script_path.parent.parent
VALIDATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "merge-validate.yml"

_loader = SourceFileLoader("run_check_ratchet_baseline", str(script_path))
mod = module_from_spec(spec_from_loader("run_check_ratchet_baseline", _loader))
# dataclasses resolves a class's module through sys.modules during decoration,
# so the loaded module must be registered before it is executed.
sys.modules[_loader.name] = mod
_loader.exec_module(mod)

BASELINE = "backend/tests/architecture/brand_consistency_baseline.txt"
ARCH = "backend/tests/architecture"
READ_CREDENTIAL_ALLOWLIST = "backend/tests/unit/api/read_credential_jwt_only_allowlist.txt"

# The read-credential allowlist carries a frozen header, so every fixture below
# keeps its counts consistent with its entries - the parser rejects drift.
_READ_CREDENTIAL_BASE_HEADER = "# Frozen (test):\n#   read routes total: 3\n#   jwt_only: 1   shared_secret: 1   any_credential: 1   public/exempt: 0\n"
_READ_CREDENTIAL_BASE = _READ_CREDENTIAL_BASE_HEADER + ("jwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n")
_READ_CREDENTIAL_LOOSENED = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 2   shared_secret: 1   any_credential: 1   public/exempt: 0\njwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\treason extra\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
_READ_CREDENTIAL_TIGHTENED = "# Frozen (test):\n#   read routes total: 2\n#   jwt_only: 0   shared_secret: 1   any_credential: 1   public/exempt: 0\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
_READ_CREDENTIAL_KIND_CHANGED = "# Frozen (test):\n#   read routes total: 3\n#   jwt_only: 0   shared_secret: 2   any_credential: 1   public/exempt: 0\nshared_secret\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
_READ_CREDENTIAL_REWORDED = _READ_CREDENTIAL_BASE_HEADER + ("jwt_only\tGET\t/api/v1/a\ta better reason\nshared_secret\tGET\t/scim/v2/b\tanother reason\n")
_READ_CREDENTIAL_RENAMED = _READ_CREDENTIAL_BASE_HEADER + ("jwt_only\tGET\t/api/v1/renamed\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n")
_READ_CREDENTIAL_RENAMED_KIND = "# Frozen (test):\n#   read routes total: 3\n#   jwt_only: 0   shared_secret: 2   any_credential: 1   public/exempt: 0\nshared_secret\tGET\t/api/v1/renamed\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
_READ_CREDENTIAL_SCIM_ADDED = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 1   shared_secret: 2   any_credential: 1   public/exempt: 0\njwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\nshared_secret\tGET\t/scim/v2/Schemas\tSCIM shared secret\n"
_READ_CREDENTIAL_NON_SCIM_SHARED_ADDED = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 1   shared_secret: 2   any_credential: 1   public/exempt: 0\njwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/api/v1/extra\treason extra\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
_READ_CREDENTIAL_STALE_HEADER = _READ_CREDENTIAL_BASE_HEADER + ("jwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\treason extra\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n")
_READ_CREDENTIAL_BAD_ARITHMETIC = "# Frozen (test):\n#   read routes total: 9\n#   jwt_only: 1   shared_secret: 1   any_credential: 1   public/exempt: 0\njwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"

# FAR-3769: justified ADDED jwt_only entry (5 fields: reason + named owner),
# with the frozen header counts updated consistently (jwt_only 1 -> 2 and
# read routes total 3 -> 4 together).
APPROVAL_LABEL = "read-credential-addition-approved"
_READ_CREDENTIAL_JUSTIFIED_HEADER = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 2   shared_secret: 1   any_credential: 1   public/exempt: 0\n"
_READ_CREDENTIAL_JUSTIFIED_ADDED = _READ_CREDENTIAL_JUSTIFIED_HEADER + ("jwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\thuman-only admin read\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n")
_READ_CREDENTIAL_JUSTIFIED_ADDED_LEGACY = _READ_CREDENTIAL_JUSTIFIED_HEADER + ("jwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\thuman-only admin read\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n")
_READ_CREDENTIAL_TWO_ADDED = "# Frozen (test):\n#   read routes total: 5\n#   jwt_only: 3   shared_secret: 1   any_credential: 1   public/exempt: 0\n" + (
    "jwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\thuman-only admin read\tsecurity-team\njwt_only\tGET\t/api/v1/other\tanother human-only read\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
)
_READ_CREDENTIAL_JUSTIFIED_STALE_HEADER = _READ_CREDENTIAL_BASE_HEADER + ("jwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\thuman-only admin read\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n")
_READ_CREDENTIAL_JUSTIFIED_BAD_ARITHMETIC = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 2   shared_secret: 1   any_credential: 2   public/exempt: 0\n" + (
    "jwt_only\tGET\t/api/v1/a\treason a\njwt_only\tGET\t/api/v1/extra\thuman-only admin read\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
)
_READ_CREDENTIAL_NON_SCIM_SHARED_ADDED_OWNED = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 1   shared_secret: 2   any_credential: 1   public/exempt: 0\n" + (
    "jwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/api/v1/extra\treason extra\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n"
)
_READ_CREDENTIAL_SCIM_ADDED_OWNED = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 1   shared_secret: 2   any_credential: 1   public/exempt: 0\n" + (
    "jwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\nshared_secret\tGET\t/scim/v2/Schemas\tSCIM shared secret\n"
)

# FAR-3184: the no-explicit-any bulk-suppression ratchet is a coupled pair - the
# JS gate's ``const BASELINE = N`` and the committed per-file counts.
ESLINT_SCRIPT = "frontend/scripts/check-eslint-suppressions.mjs"
ESLINT_SUPPRESSIONS = "frontend/eslint-suppressions.json"
ESLINT_SOURCE = "frontend/src/a.spec.ts"


def _eslint_script(baseline: int) -> str:
    return f"#!/usr/bin/env node\n\nconst BASELINE = {baseline}\n"


def _eslint_suppressions(counts: dict[str, int]) -> str:
    payload = {path: {"@typescript-eslint/no-explicit-any": {"count": count}} for path, count in counts.items()}
    return json.dumps(payload, indent=2) + "\n"


def _eslint_ratchet_texts(baseline: int, counts: dict[str, int]) -> dict[str, str]:
    return {ESLINT_SCRIPT: _eslint_script(baseline), ESLINT_SUPPRESSIONS: _eslint_suppressions(counts)}


def _ratchet(key: str) -> mod.Ratchet:
    return next(ratchet for ratchet in mod.RATCHETS if ratchet.key == key)


# ---------------------------------------------------------------------------
# Counted-baseline parser (brand) - legacy mode, unchanged
# ---------------------------------------------------------------------------
def test_parse_baseline_ignores_comments_and_blank_lines():
    text = "# comment\n\nfoo.py\t2\nbar.py\t0\n"

    assert mod.parse_baseline(text, source="t") == {"foo.py": 2, "bar.py": 0}


def test_parse_baseline_rejects_a_line_without_a_tab():
    with pytest.raises(mod.RatchetError, match="malformed"):
        mod.parse_baseline("no-tab-here\n", source="t")


def test_parse_baseline_rejects_a_non_integer_count():
    with pytest.raises(mod.RatchetError, match="not an integer"):
        mod.parse_baseline("foo.py\tmany\n", source="t")


def test_parse_baseline_rejects_a_negative_count():
    with pytest.raises(mod.RatchetError, match="negative"):
        mod.parse_baseline("foo.py\t-1\n", source="t")


def test_parse_baseline_rejects_a_duplicate_path():
    with pytest.raises(mod.RatchetError, match="duplicate"):
        mod.parse_baseline("foo.py\t1\nfoo.py\t2\n", source="t")


# ---------------------------------------------------------------------------
# Option-like git arguments (argument-injection hardening)
# ---------------------------------------------------------------------------
def test_validated_git_arg_accepts_a_revision():
    assert mod._validated_git_arg("origin/main", "revision") == "origin/main"


@pytest.mark.parametrize("value", ["", "--output=/tmp/pwn", "-c core.pager=cat"])
def test_validated_git_arg_rejects_option_like_values(value):
    with pytest.raises(mod.RatchetError, match="option-like"):
        mod._validated_git_arg(value, "revision")


# ---------------------------------------------------------------------------
# Counted-baseline comparison (brand)
# ---------------------------------------------------------------------------
def test_compare_flags_an_added_entry():
    added, raised = mod.compare({"a.py": 1}, {"a.py": 1, "b.py": 3})

    assert added == ["b.py"]
    assert not raised


def test_compare_flags_a_raised_count():
    added, raised = mod.compare({"a.py": 1}, {"a.py": 4})

    assert not added
    assert raised == [("a.py", 1, 4)]


def test_compare_allows_a_lowered_count_and_a_removed_entry():
    added, raised = mod.compare({"a.py": 4, "b.py": 2}, {"a.py": 1})

    assert not added
    assert not raised


def test_compare_allows_an_unchanged_baseline():
    added, raised = mod.compare({"a.py": 4}, {"a.py": 4})

    assert not added
    assert not raised


def test_path_exists_at_rev_fails_closed_on_a_bad_rev(tmp_path):
    repo = _make_repo(tmp_path)

    with pytest.raises(mod.RatchetError, match="does not resolve"):
        mod._path_exists_at_rev(repo, "does-not-exist-xyz", "base.txt")


def test_without_new_file_entries_drops_only_files_absent_at_base(tmp_path):
    repo = _make_repo(tmp_path)
    _write_file(repo, "pre_existing.py", "clean\n")
    _commit_all(repo, "add a file that has no brand allowance")

    base = {"a.py": 1}
    current = {"a.py": 1, "pre_existing.py": 2, "brand_new.py": 3}

    result = mod._without_new_file_entries(repo, "HEAD", base, current)

    assert result == {"a.py": 1, "pre_existing.py": 2}


def test_without_new_file_entries_returns_current_when_nothing_was_added(tmp_path):
    repo = _make_repo(tmp_path)
    base = {"a.py": 1}
    current = {"a.py": 2}

    assert mod._without_new_file_entries(repo, "HEAD", base, current) == current


# ---------------------------------------------------------------------------
# Per-ratchet direction: loosening fails, tightening passes
# ---------------------------------------------------------------------------
_SHELL_BASE = 'uv run coverage report --include="src/pkg/auth/*" --fail-under=90\nuv run coverage report --fail-under=80\n'
_SHELL_LOOSENED = 'uv run coverage report --include="src/pkg/auth/*" --fail-under=89\nuv run coverage report --fail-under=80\n'
_SHELL_TIGHTENED = _SHELL_BASE.replace("fail-under=90", "fail-under=91")

_GATE_BASE = "COVERAGE_THRESHOLD = 90\nBRANCH_COVERAGE_THRESHOLD = 90\nTINY_DIFF_THRESHOLD = 5\n"
_GATE_LOOSENED = _GATE_BASE.replace("COVERAGE_THRESHOLD = 90", "COVERAGE_THRESHOLD = 89")
_GATE_TIGHTENED = _GATE_BASE.replace("COVERAGE_THRESHOLD = 90", "COVERAGE_THRESHOLD = 91")

_PYPROJECT_MYPY_BASE = '[tool.mypy]\nstrict = true\n\n[[tool.mypy.overrides]]\nmodule = "a"\nignore_missing_imports = true\n'
_PYPROJECT_MYPY_LOOSENED = '[tool.mypy]\nstrict = true\n\n[[tool.mypy.overrides]]\nmodule = ["a", "b"]\nignore_missing_imports = true\n'
_PYPROJECT_MYPY_TIGHTENED = '[tool.mypy]\nstrict = true\n\n[[tool.mypy.overrides]]\nmodule = "a"\n'

_TRANSPORT_BASE = '{"version": 2, "modules": ["tests/x.py"], "violations": {"tests/x.py::test_a": [{"kind": "unused_route", "fingerprint": "aaaaaaaaaaaaaaaa"}]}}\n'
_TRANSPORT_LOOSENED = '{"version": 2, "modules": ["tests/x.py"], "violations": {"tests/x.py::test_a": [{"kind": "unused_route", "fingerprint": "aaaaaaaaaaaaaaaa"}, {"kind": "unused_route", "fingerprint": "bbbbbbbbbbbbbbbb"}]}}\n'
_TRANSPORT_TIGHTENED = '{"version": 2, "modules": ["tests/x.py"], "violations": {}}\n'

_CONTRACT_ROUNDTRIP_BASE = '{"version": 1, "uncovered_routes": ["get /api/v1/agents", "post /api/v1/agents"]}\n'
_CONTRACT_ROUNDTRIP_LOOSENED = '{"version": 1, "uncovered_routes": ["get /api/v1/agents", "post /api/v1/agents", "delete /api/v1/agents/{agent_id}"]}\n'
_CONTRACT_ROUNDTRIP_TIGHTENED = '{"version": 1, "uncovered_routes": ["get /api/v1/agents"]}\n'

# The mutation baseline (FAR-2706) is ONE file with two shrink-only sections:
# reviewed survivors (an added key is a loosening) and per-module kill-rate
# floors (a lowered floor is a loosening). Each generated fixture keeps the
# other section valid so both parsers accept it.
_MUTATION_ENTRY: dict[str, str] = {"ticket": "FAR-2706", "reviewed": "2026-11-29", "reason": "equivalent guard"}
_MUTATION_MODULE: dict[str, object] = {"min_rate": 0.9, "ticket": "FAR-2706", "reviewed": "2026-11-29"}


def _mutation_baseline(*, survivors: dict[str, object] | None = None, kill_rate: dict[str, object] | None = None) -> str:
    survivors = {"farna.core.a.x_b__mutmut_1": _MUTATION_ENTRY} if survivors is None else survivors
    kill_rate = {"farna.core.a": _MUTATION_MODULE} if kill_rate is None else kill_rate
    return json.dumps({"version": 1, "survivors": survivors, "kill_rate": kill_rate}) + "\n"


_MUTATION_SURVIVORS_BASE = _mutation_baseline()
_MUTATION_SURVIVORS_LOOSENED = _mutation_baseline(survivors={"farna.core.a.x_b__mutmut_1": _MUTATION_ENTRY, "farna.core.a.x_c__mutmut_2": _MUTATION_ENTRY})
_MUTATION_SURVIVORS_TIGHTENED = _mutation_baseline(survivors={})
_MUTATION_KILL_RATE_BASE = _mutation_baseline()
_MUTATION_KILL_RATE_LOOSENED = _mutation_baseline(kill_rate={"farna.core.a": {**_MUTATION_MODULE, "min_rate": 0.8}})
_MUTATION_KILL_RATE_TIGHTENED = _mutation_baseline(kill_rate={"farna.core.a": {**_MUTATION_MODULE, "min_rate": 0.95}})

# The reviewed-equivalent register (FAR-3174) is a DISTINCT class: a well-formed
# addition is tightenable (it removes no test strength); what fails is an entry
# that lost its review (no justification, or no owner ticket).
_EQUIVALENT_ENTRY: dict[str, str] = {"justification": "the loop always overwrites the initial value", "owner": "FAR-3174", "reviewed": "2026-12-11"}
_UNREVIEWED_EQUIVALENT_ENTRY: dict[str, str] = {"justification": "no owner given"}


def _mutation_equivalent_baseline(*, equivalents: dict[str, object]) -> str:
    return json.dumps({"version": 1, "equivalent_survivors": equivalents}) + "\n"


_MUTATION_EQUIVALENTS_BASE = _mutation_equivalent_baseline(equivalents={"farna.core.a.x_b__mutmut_2": _EQUIVALENT_ENTRY})
_MUTATION_EQUIVALENTS_LOOSENED = _mutation_equivalent_baseline(equivalents={"farna.core.a.x_b__mutmut_2": _EQUIVALENT_ENTRY, "farna.core.a.x_c__mutmut_3": _UNREVIEWED_EQUIVALENT_ENTRY})
_MUTATION_EQUIVALENTS_TIGHTENED = _mutation_equivalent_baseline(equivalents={})

#: ``(key, base text, loosened text, tightened text)`` for every registry entry.
#: A coupled ratchet (one parsed from several files) supplies a ``{path: text}``
#: mapping per side instead of one string.
_RATCHET_CASE = str | dict[str, str]
_CASES: dict[str, tuple[_RATCHET_CASE, _RATCHET_CASE, _RATCHET_CASE]] = {
    "brand-consistency": ("a.md\t2\n", "a.md\t3\n", "a.md\t1\n"),
    "audit-coverage": ("a.py:f\nb.py:g\n", "a.py:f\nb.py:g\nc.py:h\n", "a.py:f\n"),
    "duplicate-test-body": (
        "p.py:<module>:test_a=test_b\np.py:<module>:test_c=test_d\n",
        "p.py:<module>:test_a=test_b\np.py:<module>:test_c=test_d\nq.py:<module>:test_e=test_f\n",
        "p.py:<module>:test_a=test_b\n",
    ),
    "duplicate-validation-predicate": (
        '{"block": ["a.py:f", "b.py:g"]}\n{"block": ["c.py:h", "d.py:i"]}\n',
        '{"block": ["a.py:f", "b.py:g"]}\n{"block": ["c.py:h", "d.py:i"]}\n{"block": ["e.py:j", "f.py:k"]}\n',
        '{"block": ["a.py:f", "b.py:g"]}\n',
    ),
    "noop-bdd-then": ("bdd/test_a.py:one\nbdd/test_a.py:two\n", "bdd/test_a.py:one\nbdd/test_a.py:two\nbdd/test_a.py:three\n", "bdd/test_a.py:one\n"),
    "self-asserting-bdd": ("# header only\n", "bdd/test_a.py:one\n", "# still empty\n"),
    "ticket-id-comments": (
        "backend/src/a.py\tFAR-1\nbackend/src/a.py\tFAR-2\n",
        "backend/src/a.py\tFAR-1\nbackend/src/a.py\tFAR-2\nbackend/src/a.py\tFAR-3\n",
        "backend/src/a.py\tFAR-1\n",
    ),
    "coverage-floor": ("[tool.coverage.report]\nfail_under = 80\n", "[tool.coverage.report]\nfail_under = 78\n", "[tool.coverage.report]\nfail_under = 85\n"),
    "coverage-thresholds": (_SHELL_BASE, _SHELL_LOOSENED, _SHELL_TIGHTENED),
    "coverage-gate": (_GATE_BASE, _GATE_LOOSENED, _GATE_TIGHTENED),
    "vulture-confidence": ('cmd = ["vulture", "--min-confidence", "60"]\n', 'cmd = ["vulture", "--min-confidence", "70"]\n', 'cmd = ["vulture", "--min-confidence", "50"]\n'),
    "ruff-per-file-ignores": (
        '[tool.ruff.lint.per-file-ignores]\n"tests/**" = ["S101"]\n',
        '[tool.ruff.lint.per-file-ignores]\n"tests/**" = ["S101", "S102"]\n',
        "[tool.ruff.lint.per-file-ignores]\n",
    ),
    "mypy-overrides": (_PYPROJECT_MYPY_BASE, _PYPROJECT_MYPY_LOOSENED, _PYPROJECT_MYPY_TIGHTENED),
    "excluded-packages": (
        'EXCLUDED_PACKAGES = {"load", "performance"}\n',
        'EXCLUDED_PACKAGES = {"load", "performance", "extra"}\n',
        'EXCLUDED_PACKAGES = {"load"}\n',
    ),
    "gitleaks-allowlist-paths": (
        '[allowlist]\npaths = ["tests/", "docs/"]\n',
        '[allowlist]\npaths = ["tests/", "docs/", "configs/"]\n',
        '[allowlist]\npaths = ["tests/"]\n',
    ),
    "trivyignore": ("# header\nCVE-1\nCVE-2\n", "# header\nCVE-1\nCVE-2\nCVE-3\n", "# header\nCVE-1\n"),
    "semgrepignore": ("node_modules/\nbuild/\n", "node_modules/\nbuild/\ndist/\n", "node_modules/\n"),
    "sonar-coverage-exclusions": (
        "sonar.coverage.exclusions=tests/**,docs/**\n",
        "sonar.coverage.exclusions=tests/**,docs/**,scripts/**\n",
        "sonar.coverage.exclusions=tests/**\n",
    ),
    "sonar-issue-baseline": (
        '{"bug": 0, "vulnerability": 0, "code_smell": 1}\n',
        '{"bug": 0, "vulnerability": 0, "code_smell": 2}\n',
        '{"bug": 0, "vulnerability": 0, "code_smell": 0}\n',
    ),
    "complexity-budget": (
        '{"frontend/src/a.vue": {"lines": 1400}}\n',
        '{"frontend/src/a.vue": {"lines": 1500}}\n',
        '{"frontend/src/a.vue": {"lines": 1300}}\n',
    ),
    "eslint-suppression-baseline": (
        _eslint_ratchet_texts(1, {"src/a.spec.ts": 1}),
        _eslint_ratchet_texts(2, {"src/a.spec.ts": 2}),
        _eslint_ratchet_texts(0, {}),
    ),
    "read-credential-allowlist": (
        _READ_CREDENTIAL_BASE,
        _READ_CREDENTIAL_LOOSENED,
        _READ_CREDENTIAL_TIGHTENED,
    ),
    "transport-policy": (_TRANSPORT_BASE, _TRANSPORT_LOOSENED, _TRANSPORT_TIGHTENED),
    "contract-roundtrip": (_CONTRACT_ROUNDTRIP_BASE, _CONTRACT_ROUNDTRIP_LOOSENED, _CONTRACT_ROUNDTRIP_TIGHTENED),
    "mutation-survivor-baseline": (_MUTATION_SURVIVORS_BASE, _MUTATION_SURVIVORS_LOOSENED, _MUTATION_SURVIVORS_TIGHTENED),
    "mutation-kill-rate-baseline": (_MUTATION_KILL_RATE_BASE, _MUTATION_KILL_RATE_LOOSENED, _MUTATION_KILL_RATE_TIGHTENED),
    "mutation-equivalent-survivors": (_MUTATION_EQUIVALENTS_BASE, _MUTATION_EQUIVALENTS_LOOSENED, _MUTATION_EQUIVALENTS_TIGHTENED),
}


def test_every_registry_ratchet_has_a_direction_case():
    assert set(_CASES) == {ratchet.key for ratchet in mod.RATCHETS}


def _parse_case(ratchet: mod.Ratchet, case: _RATCHET_CASE, source: str):
    if isinstance(case, dict):
        assert ratchet.parse_files is not None
        return ratchet.parse_files(case, source=source)
    assert ratchet.parse is not None
    return ratchet.parse(case, source=source)


@pytest.mark.parametrize("key", [ratchet.key for ratchet in mod.RATCHETS])
def test_ratchet_loosening_fails_and_tightening_passes(key):
    base_text, loosened_text, tightened_text = _CASES[key]
    ratchet = _ratchet(key)

    base = _parse_case(ratchet, base_text, "base")
    loosened = _parse_case(ratchet, loosened_text, "loosened")
    tightened = _parse_case(ratchet, tightened_text, "tightened")

    assert ratchet.loosenings(base, loosened)
    assert not ratchet.loosenings(base, tightened)


def test_mutation_equivalent_addition_is_tightenable_not_a_loosening():
    """A WELL-FORMED equivalent entry removes no test strength, so adding one passes."""
    ratchet = _ratchet("mutation-equivalent-survivors")
    base = ratchet.parse(_MUTATION_EQUIVALENTS_BASE, source="base")
    added = ratchet.parse(
        _mutation_equivalent_baseline(
            equivalents={
                "farna.core.a.x_b__mutmut_2": _EQUIVALENT_ENTRY,
                "farna.core.a.x_c__mutmut_3": {"justification": "provably equivalent", "owner": "FAR-3174"},
            }
        ),
        source="added",
    )

    assert not ratchet.loosenings(base, added)


def test_mutation_equivalent_missing_owner_is_a_loosening():
    """An exemption whose review was dropped is exactly the loosening this guard blocks."""
    ratchet = _ratchet("mutation-equivalent-survivors")
    base = ratchet.parse(_MUTATION_EQUIVALENTS_BASE, source="base")
    unreviewed = ratchet.parse(_MUTATION_EQUIVALENTS_LOOSENED, source="unreviewed")

    findings = ratchet.loosenings(base, unreviewed)

    assert any("owner" in finding for finding in findings)


def test_coverage_gate_tiny_diff_is_looser_when_raised():
    ratchet = _ratchet("coverage-gate")
    base = ratchet.parse(_GATE_BASE, source="base")

    raised = ratchet.parse(_GATE_BASE.replace("TINY_DIFF_THRESHOLD = 5", "TINY_DIFF_THRESHOLD = 10"), source="raised")
    lowered = ratchet.parse(_GATE_BASE.replace("TINY_DIFF_THRESHOLD = 5", "TINY_DIFF_THRESHOLD = 4"), source="lowered")

    assert ratchet.loosenings(base, raised)
    assert not ratchet.loosenings(base, lowered)


def test_coverage_floor_removed_is_a_loosening():
    ratchet = _ratchet("coverage-floor")

    with pytest.raises(mod.RatchetError, match="fail_under"):
        ratchet.parse("[tool.coverage.report]\n", source="current")


def test_coverage_threshold_key_removed_is_a_loosening():
    ratchet = _ratchet("coverage-thresholds")
    base = ratchet.parse(_SHELL_BASE, source="base")
    current = ratchet.parse('uv run coverage report --include="src/pkg/auth/*" --fail-under=90\n', source="current")

    findings = ratchet.loosenings(base, current)

    assert findings
    assert "whole-suite" in findings[0]


def test_vulture_lowered_confidence_is_a_tightening():
    ratchet = _ratchet("vulture-confidence")
    base = ratchet.parse('cmd = ["vulture", "--min-confidence", "60"]\n', source="base")
    current = ratchet.parse('cmd = ["vulture", "--min-confidence", "40"]\n', source="current")

    assert not ratchet.loosenings(base, current)


def test_mypy_disable_error_code_gain_is_a_loosening():
    ratchet = _ratchet("mypy-overrides")
    base = ratchet.parse(_PYPROJECT_MYPY_BASE, source="base")
    current = ratchet.parse(
        '[tool.mypy]\nstrict = true\n\n[[tool.mypy.overrides]]\nmodule = "a"\nignore_missing_imports = true\ndisable_error_code = ["return"]\n',
        source="current",
    )

    findings = ratchet.loosenings(base, current)

    assert findings
    assert "disable_error_code" in findings[0]


def test_mypy_loose_when_false_flip_is_a_loosening():
    ratchet = _ratchet("mypy-overrides")
    base = ratchet.parse(_PYPROJECT_MYPY_BASE, source="base")
    current = ratchet.parse(_PYPROJECT_MYPY_BASE + "disallow_untyped_defs = false\n", source="current")

    findings = ratchet.loosenings(base, current)

    assert findings
    assert "disallow_untyped_defs" in findings[0]


def test_mypy_loose_when_false_flipped_back_to_true_is_a_tightening():
    ratchet = _ratchet("mypy-overrides")
    base = ratchet.parse(_PYPROJECT_MYPY_BASE + "disallow_untyped_defs = false\n", source="base")
    current = ratchet.parse(_PYPROJECT_MYPY_BASE + "disallow_untyped_defs = true\n", source="current")

    assert not ratchet.loosenings(base, current)


def test_mypy_unclassified_option_change_fails_closed():
    ratchet = _ratchet("mypy-overrides")
    base = ratchet.parse(_PYPROJECT_MYPY_BASE, source="base")
    current = ratchet.parse(_PYPROJECT_MYPY_BASE + "some_new_knob = true\n", source="current")

    with pytest.raises(mod.RatchetError, match="no known polarity"):
        ratchet.loosenings(base, current)


# ---------------------------------------------------------------------------
# Sonar issue baseline (FAR-3080): a raised count is a loosening
# ---------------------------------------------------------------------------
def test_sonar_issue_baseline_raised_count_is_a_loosening():
    ratchet = _ratchet("sonar-issue-baseline")
    base = ratchet.parse('{"bug": 0, "vulnerability": 0, "code_smell": 1}\n', source="base")
    current = ratchet.parse('{"bug": 0, "vulnerability": 0, "code_smell": 2}\n', source="current")

    findings = ratchet.loosenings(base, current)

    assert findings
    assert "code_smell" in findings[0]
    assert "1" in findings[0]
    assert "2" in findings[0]


def test_sonar_issue_baseline_lowered_count_is_a_tightening():
    ratchet = _ratchet("sonar-issue-baseline")
    base = ratchet.parse('{"bug": 1, "vulnerability": 0, "code_smell": 3}\n', source="base")
    current = ratchet.parse('{"bug": 0, "vulnerability": 0, "code_smell": 2}\n', source="current")

    assert not ratchet.loosenings(base, current)


@pytest.mark.parametrize(
    "text",
    [
        '{"bug": "0", "vulnerability": 0, "code_smell": 0}\n',
        '{"bug": 0, "vulnerability": 0, "code_smell": -1}\n',
        '{"bug": 0, "vulnerability": 0, "code_smell": true}\n',
        '{"bug": 0, "vulnerability": 0}\n',
        '{"bug": 0, "vulnerability": 0, "code_smell": 0, "extra": 0}\n',
        "not json\n",
        "[]\n",
    ],
)
def test_sonar_issue_baseline_malformed_fails_closed(text):
    with pytest.raises(mod.RatchetError):
        mod._parse_sonar_issue_baseline(text, source="t")


# ---------------------------------------------------------------------------
# Sonar coverage exclusions: base-revision measurement-boundary mirror
# ---------------------------------------------------------------------------
def _gate_with_excludes(*patterns: str) -> str:
    return _GATE_BASE + f"_EXCLUDE_PATTERNS = {list(patterns)!r}\n"


def test_parse_coverage_gate_exclude_patterns_reads_a_literal_list():
    text = _gate_with_excludes("deploy/**", "packaging/**", "docs/**")

    assert mod._parse_coverage_gate_exclude_patterns(text, source="gate") == frozenset({"deploy/**", "packaging/**", "docs/**"})


@pytest.mark.parametrize(
    "text",
    [
        "_OTHER = ['deploy/**']\n",
        "_EXCLUDE_PATTERNS = compute()\n",
        "_EXCLUDE_PATTERNS = [1, 2]\n",
        "_EXCLUDE_PATTERNS = 'deploy/**'\n",
        "_EXCLUDE_PATTERNS = ['a']\n_EXCLUDE_PATTERNS = ['b']\n",
        "this is not ::: python\n",
    ],
    ids=["missing", "non-literal", "non-string", "bare-string", "duplicate", "syntax-error"],
)
def test_parse_coverage_gate_exclude_patterns_fails_safe_to_empty(text):
    assert not mod._parse_coverage_gate_exclude_patterns(text, source="gate")


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("packaging/**", "packaging/**"),
        ("deploy/kind/**", "deploy/**"),
        ("deploy", "deploy/**"),
        ("deploy/**", "deploy/**"),
        ("docs/examples", "docs/**"),
        ("mystery/**", None),
        ("deploy/../secrets/**", None),
        ("deploy//kind/**", None),
        ("/deploy/kind/**", None),
    ],
    ids=[
        "exact-glob",
        "subpath-glob",
        "bare-prefix",
        "same-glob",
        "subpath-without-glob",
        "unrelated",
        "traversal",
        "empty-segment",
        "absolute",
    ],
)
def test_gate_pattern_subsuming_is_conservative(pattern, expected):
    gate_patterns = frozenset({"deploy/**", "packaging/**", "docs/**"})

    assert mod._gate_pattern_subsuming(pattern, gate_patterns) == expected


def test_end_to_end_sonar_exclusion_mirroring_base_gate_is_allowed_with_evidence(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "scripts/run_coverage_gate.py", _gate_with_excludes("deploy/**", "packaging/**", "docs/**"))
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**\n")
    _commit_all(repo, "base: coverage gate excludes and sonar exclusions")
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**,deploy/kind/**,packaging/**,docs/examples/**\n")
    _commit_all(repo, "mirror measurement-boundary exclusions in sonar coverage scope")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "ALLOWED deploy/kind/** via scripts/run_coverage_gate.py _EXCLUDE_PATTERNS deploy/**" in proc.stderr
    assert "ALLOWED packaging/** via scripts/run_coverage_gate.py _EXCLUDE_PATTERNS packaging/**" in proc.stderr
    assert "ALLOWED docs/examples/** via scripts/run_coverage_gate.py _EXCLUDE_PATTERNS docs/**" in proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_unrelated_sonar_exclusion_still_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "scripts/run_coverage_gate.py", _gate_with_excludes("deploy/**", "packaging/**", "docs/**"))
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**\n")
    _commit_all(repo, "base: coverage gate excludes and sonar exclusions")
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**,mystery/**\n")
    _commit_all(repo, "add an unrelated sonar exclusion")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[sonar-coverage-exclusions]" in proc.stderr
    assert "ADDED mystery/**" in proc.stderr


@pytest.mark.parametrize(
    "pattern",
    ["deploy/../secrets/**", "deploy//kind/**", "/deploy/kind/**"],
    ids=["traversal", "empty-segment", "absolute"],
)
def test_end_to_end_malformed_sonar_exclusion_is_not_exempt(tmp_path, pattern):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "scripts/run_coverage_gate.py", _gate_with_excludes("deploy/**"))
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**\n")
    _commit_all(repo, "base: coverage gate excludes and sonar exclusions")
    _write_file(repo, "sonar-project.properties", f"sonar.coverage.exclusions=tests/**,{pattern}\n")
    _commit_all(repo, "add a malformed or escaping sonar exclusion")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[sonar-coverage-exclusions]" in proc.stderr
    assert f"ADDED {pattern}" in proc.stderr


def test_end_to_end_sonar_exemption_comes_from_the_base_gate_not_the_working_tree(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "scripts/run_coverage_gate.py", _gate_with_excludes("tests/**"))
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**\n")
    _commit_all(repo, "base: coverage gate excludes only tests")
    _write_file(repo, "scripts/run_coverage_gate.py", _gate_with_excludes("tests/**", "mystery/**"))
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**,mystery/**\n")
    _commit_all(repo, "widen the gate and sonar together in the working tree")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[sonar-coverage-exclusions]" in proc.stderr
    assert "ADDED mystery/**" in proc.stderr


def test_end_to_end_missing_base_coverage_gate_exempts_nothing(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path, omit="scripts/run_coverage_gate.py")
    _write_file(repo, "scripts/run_coverage_gate.py", _gate_with_excludes("deploy/**"))
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**,deploy/kind/**\n")
    _commit_all(repo, "add the gate and a sonar exclusion in the same change")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[sonar-coverage-exclusions]" in proc.stderr
    assert "ADDED deploy/kind/**" in proc.stderr


def test_end_to_end_unparseable_base_coverage_gate_exempts_nothing(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "scripts/run_coverage_gate.py", _GATE_BASE + "_EXCLUDE_PATTERNS = compute()\n")
    _commit_all(repo, "base: non-literal gate excludes")
    _write_file(repo, "sonar-project.properties", "sonar.coverage.exclusions=tests/**,deploy/kind/**\n")
    _commit_all(repo, "add a sonar exclusion against an unparseable gate")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[sonar-coverage-exclusions]" in proc.stderr
    assert "ADDED deploy/kind/**" in proc.stderr


# ---------------------------------------------------------------------------
# Duplicate-predicate pair semantics
# ---------------------------------------------------------------------------
def test_duplicate_predicate_shrinking_a_group_passes():
    ratchet = _ratchet("duplicate-validation-predicate")
    base = ratchet.parse('{"near_body": ["a.py:f", "b.py:g", "c.py:h"]}\n', source="base")
    current = ratchet.parse('{"near_body": ["a.py:f", "b.py:g"]}\n', source="current")

    assert not ratchet.loosenings(base, current)


def test_duplicate_predicate_adding_a_member_fails():
    ratchet = _ratchet("duplicate-validation-predicate")
    base = ratchet.parse('{"block": ["a.py:f", "b.py:g"]}\n', source="base")
    current = ratchet.parse('{"block": ["a.py:f", "b.py:g", "c.py:h"]}\n', source="current")

    assert ratchet.loosenings(base, current)


def test_duplicate_predicate_merging_two_groups_fails():
    ratchet = _ratchet("duplicate-validation-predicate")
    base = ratchet.parse('{"block": ["a.py:f", "b.py:g"]}\n{"block": ["c.py:h", "d.py:i"]}\n', source="base")
    current = ratchet.parse('{"block": ["a.py:f", "b.py:g", "c.py:h", "d.py:i"]}\n', source="current")

    assert ratchet.loosenings(base, current)


def test_duplicate_predicate_message_rename_keeps_the_same_extent():
    ratchet = _ratchet("duplicate-validation-predicate")
    base = ratchet.parse('{"detail": "old message", "modules": ["a.py", "b.py"]}\n', source="base")
    current = ratchet.parse('{"detail": "new message", "modules": ["a.py", "b.py"]}\n', source="current")

    assert not ratchet.loosenings(base, current)


@pytest.mark.parametrize(
    "text",
    [
        "not json\n",
        '{"unknown": ["a.py", "b.py"]}\n',
        '{"block": ["a.py:f"]}\n',
        '{"block": "a.py:f"}\n',
    ],
)
def test_duplicate_predicate_parse_errors_fail_closed(text):
    with pytest.raises(mod.RatchetError):
        mod._parse_json_group_pairs(text, source="t")


# ---------------------------------------------------------------------------
# Read-credential allowlist (FAR-2727 / FAR-2731)
# ---------------------------------------------------------------------------
def test_read_credential_allowlist_parses_entries_and_frozen_counts():
    parsed = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="t")

    assert parsed.entries == {("GET", "/api/v1/a"): "jwt_only", ("GET", "/scim/v2/b"): "shared_secret"}
    assert parsed.counts["read routes total"] == 3


def test_read_credential_allowlist_rejects_an_entry_the_header_does_not_count():
    with pytest.raises(mod.RatchetError, match="frozen header says"):
        mod._parse_read_credential_allowlist(_READ_CREDENTIAL_STALE_HEADER, source="t")


def test_read_credential_allowlist_rejects_inconsistent_header_arithmetic():
    with pytest.raises(mod.RatchetError, match="frozen header is inconsistent"):
        mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BAD_ARITHMETIC, source="t")


def test_read_credential_allowlist_rejects_an_unknown_kind():
    text = _READ_CREDENTIAL_BASE.replace("jwt_only\tGET\t/api/v1/a", "bogus\tGET\t/api/v1/a")

    with pytest.raises(mod.RatchetError, match="unknown credential kind"):
        mod._parse_read_credential_allowlist(text, source="t")


def test_read_credential_allowlist_rejects_a_duplicate_route():
    text = _READ_CREDENTIAL_BASE.replace(
        "shared_secret\tGET\t/scim/v2/b\tSCIM shared secret",
        "shared_secret\tGET\t/api/v1/a\tduplicate",
    )

    with pytest.raises(mod.RatchetError, match="duplicate allowlist entry"):
        mod._parse_read_credential_allowlist(text, source="t")


def test_read_credential_allowlist_rejects_a_line_without_four_fields():
    text = _READ_CREDENTIAL_BASE + "jwt_only\tGET\t/api/v1/c\n"

    with pytest.raises(mod.RatchetError, match="expected 4 tab-separated fields"):
        mod._parse_read_credential_allowlist(text, source="t")


def test_read_credential_allowlist_reason_rewording_is_not_a_loosening():
    ratchet = _ratchet("read-credential-allowlist")
    base = ratchet.parse(_READ_CREDENTIAL_BASE, source="base")
    reworded = ratchet.parse(_READ_CREDENTIAL_REWORDED, source="reworded")

    assert not ratchet.loosenings(base, reworded)


def test_read_credential_allowlist_kind_change_is_a_loosening():
    ratchet = _ratchet("read-credential-allowlist")
    base = ratchet.parse(_READ_CREDENTIAL_BASE, source="base")
    kind_changed = ratchet.parse(_READ_CREDENTIAL_KIND_CHANGED, source="kind-changed")

    findings = ratchet.loosenings(base, kind_changed)

    assert any("CHANGED" in finding for finding in findings)


def test_read_credential_allowlist_added_scim_shared_secret_route_is_not_a_loosening():
    ratchet = _ratchet("read-credential-allowlist")
    base = ratchet.parse(_READ_CREDENTIAL_BASE, source="base")
    scim_added = ratchet.parse(_READ_CREDENTIAL_SCIM_ADDED, source="scim-added")

    assert not ratchet.loosenings(base, scim_added)


def test_read_credential_allowlist_added_shared_secret_route_outside_scim_is_a_loosening():
    ratchet = _ratchet("read-credential-allowlist")
    base = ratchet.parse(_READ_CREDENTIAL_BASE, source="base")
    non_scim_added = ratchet.parse(_READ_CREDENTIAL_NON_SCIM_SHARED_ADDED, source="non-scim-added")

    findings = ratchet.loosenings(base, non_scim_added)

    assert any("ADDED" in finding and "/api/v1/extra" in finding for finding in findings)


# ---------------------------------------------------------------------------
# FAR-3769: justified addition path for the read-credential allowlist
# ---------------------------------------------------------------------------
APPROVAL_PR = 5046


def _approved() -> mod.ReadCredentialApproval:
    return mod.ReadCredentialApproval(pr_number=APPROVAL_PR, evidence=f"PR approval label {APPROVAL_LABEL}")


def _env_marker(*approvals: tuple[int, list[str]]) -> str:
    return json.dumps([{"pr": pr, "routes": routes} for pr, routes in approvals])


def _write_event_file(tmp_path: Path, payload: object) -> str:
    path = tmp_path / "github-event.json"
    text = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(text, encoding="utf-8")
    return str(path)


def _pr_labels_env(tmp_path: Path, *labels: str) -> dict[str, str]:
    event_path = _write_event_file(
        tmp_path,
        {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": label} for label in labels]}},
    )
    return {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": event_path}


def test_read_credential_allowlist_parses_five_field_entry_owner_and_reason():
    parsed = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_JUSTIFIED_ADDED, source="t")

    assert parsed.entries[("GET", "/api/v1/extra")] == "jwt_only"
    assert parsed.reasons[("GET", "/api/v1/extra")] == "human-only admin read"
    assert parsed.owners[("GET", "/api/v1/extra")] == "security-team"
    assert not parsed.owners[("GET", "/api/v1/a")]


def test_read_credential_allowlist_legacy_four_field_entry_parses_without_owner():
    parsed = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="t")

    assert not parsed.owners[("GET", "/api/v1/a")]
    assert parsed.reasons[("GET", "/api/v1/a")] == "reason a"


@pytest.mark.parametrize(
    ("line", "match"),
    [
        ("jwt_only\tGET\t/api/v1/extra\t\tsecurity-team\n", "needs a reason"),
        ("jwt_only\tGET\t/api/v1/extra\treason\t\n", "non-empty owner"),
        ("jwt_only\tGET\t/api/v1/extra\treason\towner\textra\n", "expected 4 tab-separated fields"),
        ("jwt_only\tGET\t/api/v1/extra\n", "expected 4 tab-separated fields"),
        ("jwt_only\tGET\t\tFLAG\n", "non-empty method and path"),
        ("jwt_only\t\t/api/v1/extra\treason\n", "non-empty method and path"),
    ],
)
def test_read_credential_allowlist_rejects_malformed_entries(line, match):
    header = "# Frozen (test):\n#   read routes total: 4\n#   jwt_only: 2   shared_secret: 1   any_credential: 1   public/exempt: 0\n"
    text = header + "jwt_only\tGET\t/api/v1/a\treason a\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n" + line

    with pytest.raises(mod.RatchetError, match=match):
        mod._parse_read_credential_allowlist(text, source="t")


def test_approved_five_field_jwt_only_addition_passes_with_evidence():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_JUSTIFIED_ADDED, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not findings
    assert evidence == [f"ALLOWED ADDED jwt_only GET /api/v1/extra via PR approval label {APPROVAL_LABEL} for PR #{APPROVAL_PR}; owner security-team"]


def test_env_marker_only_authorises_the_listed_route_for_its_owning_pr():
    """One labelled PR cannot authorise another PR's added route on the train."""
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_TWO_ADDED, source="current")
    approval = mod._read_credential_env_approval(_env_marker((APPROVAL_PR, ["GET /api/v1/extra"])))

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, approval)

    assert evidence == [f"ALLOWED ADDED jwt_only GET /api/v1/extra via {mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker for PR #{APPROVAL_PR}; owner security-team"]
    assert len(findings) == 1
    assert "ADDED jwt_only GET /api/v1/other" in findings[0]


def test_unapproved_jwt_only_addition_fails_naming_route_and_label_path():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_JUSTIFIED_ADDED, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, mod._NO_READ_CREDENTIAL_APPROVAL)

    assert not evidence
    assert len(findings) == 1
    assert "ADDED jwt_only GET /api/v1/extra" in findings[0]
    assert APPROVAL_LABEL in findings[0]
    assert "owner" in findings[0]


def test_approved_legacy_four_field_addition_fails_naming_missing_owner():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_JUSTIFIED_ADDED_LEGACY, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not evidence
    assert len(findings) == 1
    assert "ADDED jwt_only GET /api/v1/extra" in findings[0]
    assert "missing the named owner" in findings[0]


def test_approved_addition_missing_reason_fails_naming_reason():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    key = ("GET", "/api/v1/extra")
    current = mod.ReadCredentialAllowlist(
        entries={**base.entries, key: "jwt_only"},
        counts=base.counts,
        reasons={**base.reasons, key: ""},
        owners={**base.owners, key: "security-team"},
    )

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not evidence
    assert len(findings) == 1
    assert "ADDED jwt_only GET /api/v1/extra" in findings[0]
    assert "missing a reason" in findings[0]


def test_kind_change_fails_even_with_approval():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_KIND_CHANGED, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not evidence
    assert len(findings) == 1
    assert "CHANGED GET /api/v1/a: kind jwt_only -> shared_secret" in findings[0]
    assert APPROVAL_LABEL in findings[0]


def test_approved_non_scim_shared_secret_addition_still_fails():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_NON_SCIM_SHARED_ADDED_OWNED, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not evidence
    assert len(findings) == 1
    assert "ADDED shared_secret GET /api/v1/extra" in findings[0]
    assert "cannot be approved" in findings[0]


def test_approved_scim_shared_secret_addition_still_passes():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_SCIM_ADDED_OWNED, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not findings
    assert not evidence


def test_removed_route_still_passes_with_approval():
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_TIGHTENED, source="current")

    findings, evidence = mod._read_credential_loosenings_with_approval(base, current, _approved())

    assert not findings
    assert not evidence


@pytest.mark.parametrize(
    ("env_value", "approved", "evidence"),
    [
        ("", False, ""),
        ("   ", False, ""),
        ("false", False, ""),
        ("[]", False, ""),
        (_env_marker((APPROVAL_PR, ["GET /api/v1/extra"])), True, f"{mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker"),
    ],
)
def test_env_approval_marker_states(env_value, approved, evidence):
    result = mod._read_credential_env_approval(env_value)

    assert result.approved is approved
    assert result.evidence == evidence


def test_env_approval_marker_binds_each_route_to_its_owning_pr():
    result = mod._read_credential_env_approval(
        _env_marker(
            (APPROVAL_PR, ["GET /api/v1/extra", "GET /api/v1/other"]),
            (77, ["GET /api/v1/third"]),
        )
    )

    assert result.pr_number == 0
    assert result.provenance(("GET", "/api/v1/extra")) == f"{mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker for PR #{APPROVAL_PR}"
    assert result.provenance(("GET", "/api/v1/third")) == f"{mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker for PR #77"
    assert not result.provenance(("GET", "/api/v1/unlisted"))


@pytest.mark.parametrize(
    "env_value",
    [
        "yes",
        "1",
        "TRUE",
        "true",
        APPROVAL_LABEL,
        f"{APPROVAL_LABEL} extra",
        "{}",
        "[1]",
        '[{"pr": 5046}]',
        '[{"pr": 5046, "routes": ["GET /api/v1/extra"], "extra": 1}]',
        '[{"pr": 0, "routes": ["GET /api/v1/extra"]}]',
        '[{"pr": true, "routes": ["GET /api/v1/extra"]}]',
        '[{"pr": "5046", "routes": ["GET /api/v1/extra"]}]',
        '[{"pr": 5046, "routes": []}]',
        '[{"pr": 5046, "routes": "GET /api/v1/extra"}]',
        '[{"pr": 5046, "routes": ["GET"]}]',
        '[{"pr": 1, "routes": ["GET /api/v1/extra"]}, {"pr": 2, "routes": ["GET /api/v1/extra"]}]',
    ],
    ids=[
        "bare-yes",
        "bare-one",
        "bare-upper-true",
        "branch-wide-boolean-true",
        "bare-label",
        "label-with-trailing-text",
        "json-object-not-array",
        "non-object-entry",
        "entry-missing-routes",
        "entry-extra-key",
        "zero-pr",
        "bool-pr",
        "string-pr",
        "empty-routes",
        "routes-not-list",
        "route-without-path",
        "route-claimed-by-two-prs",
    ],
)
def test_env_approval_marker_malformed_fails_closed(env_value):
    with pytest.raises(mod.RatchetError, match="read-credential approval"):
        mod._read_credential_env_approval(env_value)


def test_event_approval_reads_the_pr_label_and_binds_the_pr(tmp_path):
    event_path = _write_event_file(tmp_path, {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": APPROVAL_LABEL}]}})

    result = mod._read_credential_event_approval("pull_request", event_path)

    assert result.approved is True
    assert result.pr_number == APPROVAL_PR
    assert result.evidence == f"PR approval label {APPROVAL_LABEL}"


def test_event_approval_absent_label_is_unapproved(tmp_path):
    event_path = _write_event_file(tmp_path, {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": "other-label"}]}})

    result = mod._read_credential_event_approval("pull_request", event_path)

    assert result.approved is False
    assert not result.evidence


def test_event_approval_ignores_pull_request_payload_for_non_pr_event(tmp_path):
    event_path = _write_event_file(tmp_path, {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": APPROVAL_LABEL}]}})

    result = mod._read_credential_event_approval("push", event_path)

    assert result.approved is False
    assert not result.evidence


def test_event_approval_non_pr_payload_without_pull_request_is_unapproved(tmp_path):
    event_path = _write_event_file(tmp_path, {"ref": "refs/heads/main"})

    result = mod._read_credential_event_approval("push", event_path)

    assert result.approved is False
    assert not result.evidence


def test_event_approval_without_event_path_or_name_is_unapproved():
    result = mod._read_credential_event_approval("", "")

    assert result.approved is False
    assert not result.evidence


@pytest.mark.parametrize(
    ("event_name", "payload", "match"),
    [
        ("pull_request", None, "GITHUB_EVENT_PATH is not set"),
        ("pull_request", "not json", "not valid JSON"),
        ("pull_request", "[]", "must contain a JSON object"),
        ("pull_request", {}, "no 'pull_request' object"),
        ("pull_request", {"pull_request": None}, "'pull_request' must be an object"),
        ("pull_request", {"pull_request": {"labels": []}}, "number.*positive integer"),
        ("pull_request", {"pull_request": {"number": True, "labels": []}}, "number.*positive integer"),
        ("pull_request", {"pull_request": {"number": APPROVAL_PR, "labels": "nope"}}, "labels' must be a list"),
        ("pull_request", {"pull_request": {"number": APPROVAL_PR, "labels": ["nope"]}}, "label must be an object"),
        ("pull_request", {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": 1}]}}, "string 'name'"),
        ("pull_request", {"pull_request": {"number": 0, "labels": []}}, "number.*positive integer"),
    ],
    ids=[
        "missing-path",
        "invalid-json",
        "non-object",
        "no-pull-request",
        "pull-request-null",
        "missing-pr-number",
        "bool-pr-number",
        "labels-not-list",
        "label-not-object",
        "label-name-not-string",
        "zero-pr-number",
    ],
)
def test_event_approval_malformed_payload_fails_closed(tmp_path, event_name, payload, match):
    event_path = "" if payload is None else _write_event_file(tmp_path, payload)

    with pytest.raises(mod.RatchetError, match=match):
        mod._read_credential_event_approval(event_name, event_path)


def test_event_approval_unreadable_event_path_fails_closed(tmp_path):
    missing = str(tmp_path / "missing-event.json")

    with pytest.raises(mod.RatchetError, match="could not read"):
        mod._read_credential_event_approval("pull_request", missing)


def test_event_approval_non_pr_unreadable_payload_is_unapproved(tmp_path):
    missing = str(tmp_path / "missing-event.json")

    result = mod._read_credential_event_approval("push", missing)

    assert result.approved is False


def test_event_approval_non_pr_invalid_json_is_unapproved(tmp_path):
    event_path = _write_event_file(tmp_path, "not json")

    result = mod._read_credential_event_approval("push", event_path)

    assert result.approved is False
    assert not result.evidence


def test_event_approval_non_pr_non_object_payload_is_unapproved(tmp_path):
    event_path = _write_event_file(tmp_path, "[]")

    result = mod._read_credential_event_approval("push", event_path)

    assert result.approved is False
    assert not result.evidence


def test_read_credential_context_check_reads_the_route_bound_approval_marker(monkeypatch):
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_JUSTIFIED_ADDED, source="current")
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv(
        mod.READ_CREDENTIAL_APPROVAL_ENV_VAR,
        _env_marker((APPROVAL_PR, ["GET /api/v1/extra"])),
    )

    findings, evidence = mod._read_credential_context_check(Path(), "HEAD", base, current)

    assert not findings
    assert len(evidence) == 1
    assert f"{mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker for PR #{APPROVAL_PR}" in evidence[0]


def test_addition_approval_prefers_event_label_over_env(monkeypatch, tmp_path):
    event_path = _write_event_file(tmp_path, {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": APPROVAL_LABEL}]}})
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", event_path)
    monkeypatch.setenv(
        mod.READ_CREDENTIAL_APPROVAL_ENV_VAR,
        _env_marker((APPROVAL_PR, ["GET /api/v1/extra"])),
    )

    result = mod._read_credential_addition_approval()

    assert result.approved is True
    assert result.pr_number == APPROVAL_PR
    assert result.evidence == f"PR approval label {APPROVAL_LABEL}"


def test_addition_approval_uses_env_marker_when_no_event_context(monkeypatch):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv(
        mod.READ_CREDENTIAL_APPROVAL_ENV_VAR,
        _env_marker((APPROVAL_PR, ["GET /api/v1/extra"])),
    )

    result = mod._read_credential_addition_approval()

    assert result.approved is True
    assert result.provenance(("GET", "/api/v1/extra")) == f"{mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker for PR #{APPROVAL_PR}"
    assert APPROVAL_LABEL not in result.evidence


def test_addition_approval_malformed_env_fails_even_with_event_label(monkeypatch, tmp_path):
    event_path = _write_event_file(tmp_path, {"pull_request": {"number": APPROVAL_PR, "labels": [{"name": APPROVAL_LABEL}]}})
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", event_path)
    monkeypatch.setenv(mod.READ_CREDENTIAL_APPROVAL_ENV_VAR, "yes")

    with pytest.raises(mod.RatchetError, match="malformed"):
        mod._read_credential_addition_approval()


def test_apply_rename_mappings_preserves_reason_and_owner():
    header = "# Frozen (test):\n#   read routes total: 3\n#   jwt_only: 1   shared_secret: 1   any_credential: 1   public/exempt: 0\n"
    base = mod._parse_read_credential_allowlist(header + "jwt_only\tGET\t/api/v1/a\treason a\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n", source="base")
    current = mod._parse_read_credential_allowlist(header + "jwt_only\tGET\t/api/v1/renamed\treason a\tsecurity-team\nshared_secret\tGET\t/scim/v2/b\tSCIM shared secret\n", source="current")
    mappings = _rename_mappings("read-credential-allowlist", "GET /api/v1/a", "GET /api/v1/renamed")

    result = mod._apply_rename_mappings("read-credential-allowlist", base, current, mappings)

    assert result.entries[("GET", "/api/v1/renamed")] == "jwt_only"
    assert result.reasons[("GET", "/api/v1/renamed")] == "reason a"
    assert result.owners[("GET", "/api/v1/renamed")] == "security-team"
    assert ("GET", "/api/v1/a") not in result.reasons
    assert ("GET", "/api/v1/a") not in result.owners


# ---------------------------------------------------------------------------
# Reviewed rename map: validation, proofs, and application
# ---------------------------------------------------------------------------
def _rename_mapping_entry(
    ratchet: str = "audit-coverage",
    old: object = "old.py:f",
    new: object = "new.py:g",
) -> dict[str, object]:
    return {
        "ratchet": ratchet,
        "old": old,
        "new": new,
        "ticket": "FAR-4315",
        "reason": "renamed in test",
        "evidence": "git diff test",
    }


def _rename_payload(*entries: object) -> str:
    return json.dumps({"version": 1, "mappings": list(entries)}) + "\n"


def _rename_mappings(ratchet: str, old: object, new: object):
    parsed = mod.parse_rename_mappings(_rename_payload(_rename_mapping_entry(ratchet, old, new)), source="t")
    return parsed[ratchet]


def _write_renames(repo: Path, entries: list[dict[str, object]]) -> None:
    _write_file(repo, mod.RENAMES_PATH, _rename_payload(*entries))


def test_parse_rename_mappings_accepts_a_valid_mapping():
    parsed = mod.parse_rename_mappings(_rename_payload(_rename_mapping_entry()), source="t")

    assert parsed["audit-coverage"][0].old == "old.py:f"
    assert parsed["audit-coverage"][0].new == "new.py:g"
    assert parsed["audit-coverage"][0].ticket == "FAR-4315"


def test_parse_rename_mappings_rejects_a_missing_required_field():
    entry = _rename_mapping_entry()
    del entry["reason"]

    with pytest.raises(mod.RatchetError, match="missing required field"):
        mod.parse_rename_mappings(_rename_payload(entry), source="t")


def test_parse_rename_mappings_rejects_a_missing_mappings_field():
    with pytest.raises(mod.RatchetError, match="missing required field 'mappings'"):
        mod.parse_rename_mappings('{"version": 1}\n', source="t")


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("not json\n", "not valid JSON"),
        ("[]\n", "expected a JSON object"),
        ('{"version": 2, "mappings": []}\n', "version"),
        ('{"version": 1, "mappings": [{"ratchet": "audit-coverage", "old": "a", "new": "b", "ticket": "X", "reason": "r", "evidence": "e"}]}\n', "ticket"),
        ('{"version": 1, "mappings": [{"ratchet": "nope", "old": "a", "new": "b", "ticket": "FAR-1", "reason": "r", "evidence": "e"}]}\n', "unknown ratchet"),
        ('{"version": 1, "mappings": [{"ratchet": "audit-coverage", "old": "a", "new": "a", "ticket": "FAR-1", "reason": "r", "evidence": "e"}]}\n', "must differ"),
    ],
)
def test_parse_rename_mappings_rejects_invalid_documents(text, match):
    with pytest.raises(mod.RatchetError, match=match):
        mod.parse_rename_mappings(text, source="t")


def test_parse_rename_mappings_rejects_a_duplicate_mapping():
    entry = _rename_mapping_entry()

    with pytest.raises(mod.RatchetError, match="duplicate rename mapping"):
        mod.parse_rename_mappings(_rename_payload(entry, dict(entry)), source="t")


def test_parse_rename_mappings_rejects_an_ambiguous_old_key():
    first = _rename_mapping_entry(old="a.py:f", new="b.py:g")
    second = _rename_mapping_entry(old="a.py:f", new="c.py:h")

    with pytest.raises(mod.RatchetError, match="ambiguous rename mapping"):
        mod.parse_rename_mappings(_rename_payload(first, second), source="t")


def test_parse_rename_mappings_rejects_an_ambiguous_new_key():
    first = _rename_mapping_entry(old="a.py:f", new="c.py:h")
    second = _rename_mapping_entry(old="b.py:g", new="c.py:h")

    with pytest.raises(mod.RatchetError, match="ambiguous rename mapping"):
        mod.parse_rename_mappings(_rename_payload(first, second), source="t")


def test_parse_rename_mappings_rejects_a_chained_mapping():
    first = _rename_mapping_entry(old="a.py:f", new="b.py:g")
    second = _rename_mapping_entry(old="b.py:g", new="c.py:h")

    with pytest.raises(mod.RatchetError, match="chained rename mapping"):
        mod.parse_rename_mappings(_rename_payload(first, second), source="t")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("/api/v1/a", "GET /api/v1/renamed"),
        ("GET /api/v1/a", "/api/v1/renamed"),
        ("GET /api/v1/a", "get /api/v1/renamed"),
    ],
)
def test_parse_rename_mappings_requires_full_route_method_path_pairs(old, new):
    entry = _rename_mapping_entry("read-credential-allowlist", old, new)

    with pytest.raises(mod.RatchetError, match=r"METHOD /path|uppercase HTTP method"):
        mod.parse_rename_mappings(_rename_payload(entry), source="t")


def test_parse_rename_mappings_rejects_a_malformed_predicate_key():
    entry = _rename_mapping_entry("duplicate-validation-predicate", ["constant", "a.py"], ["constant", "b.py"])

    with pytest.raises(mod.RatchetError, match="3-element list"):
        mod.parse_rename_mappings(_rename_payload(entry), source="t")


@pytest.mark.parametrize(
    ("base", "current", "match"),
    [
        ({"x.py:y"}, {"new.py:g"}, "missing from the base baseline"),
        ({"old.py:f"}, {"old.py:f", "new.py:g"}, "still present in the working tree"),
        ({"old.py:f", "new.py:g"}, {"new.py:g"}, "already present in the base baseline"),
        ({"old.py:f"}, set(), "missing from the working tree"),
    ],
)
def test_rename_mapping_proofs_reject_non_renames(base, current, match):
    mappings = _rename_mappings("audit-coverage", "old.py:f", "new.py:g")

    with pytest.raises(mod.RatchetError, match=match):
        mod._apply_rename_mappings("audit-coverage", frozenset(base), frozenset(current), mappings)


def test_apply_rename_mappings_rewrites_base_key_and_preserves_value():
    mappings = _rename_mappings("brand-consistency", "a.md", "b.md")

    result = mod._apply_rename_mappings("brand-consistency", {"a.md": 2}, {"b.md": 2}, mappings)

    assert result == {"b.md": 2}


def test_apply_rename_mappings_rewrites_route_pair_key_and_preserves_kind():
    mappings = _rename_mappings("read-credential-allowlist", "GET /api/v1/a", "GET /api/v1/renamed")
    base = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_BASE, source="base")
    current = mod._parse_read_credential_allowlist(_READ_CREDENTIAL_RENAMED, source="current")

    result = mod._apply_rename_mappings("read-credential-allowlist", base, current, mappings)

    assert result.entries[("GET", "/api/v1/renamed")] == "jwt_only"


def test_drop_inherited_retired_mappings_ignores_only_landed_base_history():
    mappings = _rename_mappings("audit-coverage", "old.py:f", "new.py:g")
    inherited = frozenset({("audit-coverage", "old.py:f", "new.py:g")})

    kept = mod._drop_inherited_retired_mappings(
        "audit-coverage",
        frozenset({"new.py:g"}),
        frozenset({"new.py:g"}),
        mappings,
        inherited,
    )

    assert not kept


def test_drop_inherited_retired_mappings_keeps_a_mapping_still_needed():
    mappings = _rename_mappings("audit-coverage", "old.py:f", "new.py:g")
    inherited = frozenset({("audit-coverage", "old.py:f", "new.py:g")})

    kept = mod._drop_inherited_retired_mappings(
        "audit-coverage",
        frozenset({"old.py:f"}),
        frozenset({"new.py:g"}),
        mappings,
        inherited,
    )

    assert kept == mappings


# ---------------------------------------------------------------------------
# End-to-end: real subprocess against a throwaway git repository
# ---------------------------------------------------------------------------
_TIMEOUT_SECONDS = 60

_PYPROJECT_FIXTURE = '[tool.ruff.lint.per-file-ignores]\n"tests/**" = ["S101"]\n\n[tool.mypy]\nstrict = true\n\n[[tool.mypy.overrides]]\nmodule = "some_untyped"\nignore_missing_imports = true\n\n[tool.coverage.report]\nfail_under = 80\n'

#: Minimal valid content for EVERY registry ratchet, keyed by repo-relative path.
_RATCHET_FIXTURES: dict[str, str] = {
    BASELINE: "a.md\t1\n",
    f"{ARCH}/audit_coverage_baseline.txt": "admin.py:release\n",
    f"{ARCH}/duplicate_test_body_baseline.txt": "p.py:<module>:test_a=test_b\n",
    f"{ARCH}/duplicate_validation_predicate_baseline.txt": '{"block": ["a.py:f", "b.py:g"]}\n',
    f"{ARCH}/noop_bdd_then_baseline.txt": "bdd/test_a.py:a step\n",
    f"{ARCH}/self_asserting_bdd_baseline.txt": "# header only\n",
    f"{ARCH}/ticket_id_comment_baseline.txt": "# header only\n",
    "backend/pyproject.toml": _PYPROJECT_FIXTURE,
    ".github/scripts/coverage-thresholds.sh": _SHELL_BASE,
    "scripts/run_coverage_gate.py": _GATE_BASE,
    "scripts/run_vulture.py": 'cmd = ["vulture", "--min-confidence", "60"]\n',
    f"{ARCH}/test_test_suite_quality.py": 'EXCLUDED_PACKAGES = {"load"}\n',
    ".gitleaks.toml": '[allowlist]\npaths = ["tests/"]\n',
    ".trivyignore": "# header\n",
    ".semgrepignore": "node_modules/\n",
    "sonar-project.properties": "sonar.coverage.exclusions=tests/**\n",
    "sonar-issue-baseline.json": '{"bug": 0, "vulnerability": 0, "code_smell": 0}\n',
    "frontend/complexity-budget.json": '{"frontend/src/a.vue": {"lines": 1400}}\n',
    ESLINT_SCRIPT: _eslint_script(1),
    ESLINT_SUPPRESSIONS: _eslint_suppressions({"src/a.spec.ts": 1}),
    READ_CREDENTIAL_ALLOWLIST: _READ_CREDENTIAL_BASE,
    f"{ARCH}/transport_policy_baseline.json": _TRANSPORT_BASE,
    f"{ARCH}/contract_roundtrip_baseline.json": _CONTRACT_ROUNDTRIP_BASE,
    f"{ARCH}/mutation_survivor_baseline.json": _MUTATION_SURVIVORS_BASE,
}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - test helper, fixed git argv
        ["git", *args],  # noqa: S607
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=30,
    )


def _clean_env() -> dict[str, str]:
    """Drop CI base and approval hints so each test controls resolution explicitly."""
    env = dict(os.environ)
    env.pop("GITHUB_BASE_REF", None)
    env.pop("RATCHET_BASE_REV", None)
    env.pop("GITHUB_EVENT_PATH", None)
    env.pop("GITHUB_EVENT_NAME", None)
    env.pop(mod.READ_CREDENTIAL_APPROVAL_ENV_VAR, None)
    return env


def _write_file(repo: Path, relpath: str, text: str) -> None:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_repo(tmp_path: Path, baseline_text: str | None = "a.py\t1\nb.py\t2\n") -> Path:
    """A throwaway repo carrying ONLY the counted brand baseline."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ratchet-test@example.com")
    _git(repo, "config", "user.name", "Ratchet Test")
    _git(repo, "config", "commit.gpgsign", "false")
    if baseline_text is not None:
        _write_file(repo, BASELINE, baseline_text)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _make_all_ratchets_repo(tmp_path: Path, *, omit: str | tuple[str, ...] | None = None) -> Path:
    """A throwaway repo carrying a minimal valid file for every ratchet."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ratchet-test@example.com")
    _git(repo, "config", "user.name", "Ratchet Test")
    _git(repo, "config", "commit.gpgsign", "false")
    omitted = {omit} if isinstance(omit, str) else set(omit or ())
    for relpath, text in _RATCHET_FIXTURES.items():
        if relpath in omitted:
            continue
        _write_file(repo, relpath, text)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _write_baseline(repo: Path, text: str) -> None:
    _write_file(repo, BASELINE, text)


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _write_eslint_ratchet(repo: Path, *, baseline: int, counts: dict[str, int]) -> None:
    _write_file(repo, ESLINT_SCRIPT, _eslint_script(baseline))
    _write_file(repo, ESLINT_SUPPRESSIONS, _eslint_suppressions(counts))


def _run_script(repo: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = _clean_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(  # noqa: S603 - test helper, fixed argv (real script under test)
        [sys.executable, str(script_path), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout=_TIMEOUT_SECONDS,
        env=env,
    )


def _run_counted(repo: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Legacy single-ratchet mode (``--baseline``)."""
    return _run_script(repo, "--baseline", BASELINE, *args, extra_env=extra_env)


# --- legacy counted mode ---------------------------------------------------
def test_end_to_end_unchanged_baseline_passes(tmp_path):
    repo = _make_repo(tmp_path)

    proc = _run_counted(repo, "--base", "HEAD")

    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stderr


def test_end_to_end_raised_count_fails_naming_file_and_both_values(tmp_path):
    repo = _make_repo(tmp_path)
    _write_baseline(repo, "a.py\t3\nb.py\t2\n")
    _commit_all(repo, "raise a.py from 1 to 3")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "RAISED" in proc.stderr
    assert "a.py" in proc.stderr
    assert "3 > 1" in proc.stderr


def test_end_to_end_added_entry_for_an_existing_file_fails(tmp_path):
    repo = _make_repo(tmp_path)
    # c.py exists at the base tip but had no brand allowance; granting one is a
    # loosening because it gives an already-tracked file brand-copy immunity.
    _write_file(repo, "c.py", "clean\n")
    _commit_all(repo, "add c.py to the tree with no baseline entry")
    _write_baseline(repo, "a.py\t1\nb.py\t2\nc.py\t5\n")
    _commit_all(repo, "grant c.py a brand allowance")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "ADDED" in proc.stderr
    assert "c.py" in proc.stderr


def test_end_to_end_added_entry_for_a_new_file_passes(tmp_path):
    repo = _make_repo(tmp_path)
    # A genuinely new file (absent at the base tip) may be baselined at its real
    # count: the brand gate requires exactly that for non-brand identifiers.
    _write_file(repo, "c.py", "legacy\n")
    _write_baseline(repo, "a.py\t1\nb.py\t2\nc.py\t1\n")
    _commit_all(repo, "add a new file and baseline its occurrence")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "not loosened" in proc.stderr


def test_end_to_end_lowered_count_passes(tmp_path):
    repo = _make_repo(tmp_path)
    _write_baseline(repo, "a.py\t0\nb.py\t2\n")
    _commit_all(repo, "lower a.py from 1 to 0")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr


def test_end_to_end_removed_entry_passes(tmp_path):
    repo = _make_repo(tmp_path)
    _write_baseline(repo, "a.py\t1\n")
    _commit_all(repo, "remove b.py from the baseline")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr


def test_end_to_end_unreadable_explicit_base_fails_closed(tmp_path):
    repo = _make_repo(tmp_path)

    proc = _run_counted(repo, "--base", "does-not-exist-xyz")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr


def test_end_to_end_option_like_explicit_base_fails_closed(tmp_path):
    repo = _make_repo(tmp_path)

    proc = _run_counted(repo, "--base=--output=/tmp/pwn")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "option-like" in proc.stderr


def test_end_to_end_missing_working_tree_baseline_fails_closed(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / BASELINE).unlink()

    proc = _run_counted(repo, "--base", "HEAD")

    assert proc.returncode == 1, proc.stderr
    assert "missing from the working tree" in proc.stderr


def test_end_to_end_baseline_introduced_here_passes_with_notice(tmp_path):
    repo = _make_repo(tmp_path, baseline_text=None)
    _write_baseline(repo, "a.py\t2\n")
    _commit_all(repo, "introduce the baseline")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "introduces the baseline" in proc.stderr


def test_end_to_end_counted_mode_malformed_base_is_skipped(tmp_path):
    """The legacy counted mode tolerates an unreadable BASE the same way."""
    repo = _make_repo(tmp_path)
    _write_baseline(repo, "a.py\tmany\n")
    _commit_all(repo, "malformed baseline on the base")
    _write_baseline(repo, "a.py\t1\nb.py\t2\n")
    _commit_all(repo, "restore the baseline in the working tree")

    proc = _run_counted(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "SKIPPING" in proc.stderr
    assert "not an integer" in proc.stderr


def test_end_to_end_head_parent_fallback_catches_a_raise(tmp_path):
    repo = _make_repo(tmp_path)
    _write_baseline(repo, "a.py\t9\nb.py\t2\n")
    _commit_all(repo, "raise a.py with no PR base")

    proc = _run_counted(repo)

    assert proc.returncode == 1, proc.stderr
    assert "HEAD^" in proc.stderr


def test_end_to_end_ratchet_base_rev_hint_catches_a_raise_buried_in_the_push(tmp_path):
    repo = _make_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write_baseline(repo, "a.py\t9\nb.py\t2\n")
    _commit_all(repo, "raise a.py")
    (repo / "unrelated.txt").write_text("later\n", encoding="utf-8")
    _commit_all(repo, "unrelated tip commit")

    proc = _run_counted(repo, extra_env={"RATCHET_BASE_REV": base_sha})

    assert proc.returncode == 1, proc.stderr
    assert "9 > 1" in proc.stderr


def test_end_to_end_pr_merge_commit_uses_first_parent(tmp_path):
    """A PR checkout is a merge commit; its first parent is the base tip."""
    repo = _make_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_baseline(repo, "a.py\t9\nb.py\t2\n")
    _commit_all(repo, "raise on the feature branch")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")

    proc = _run_counted(repo)

    assert proc.returncode == 1, proc.stderr
    assert "first parent of the PR merge commit" in proc.stderr
    assert base_sha == _git(repo, "rev-parse", "HEAD^").stdout.strip()


def test_end_to_end_pr_context_prefers_origin_base_over_head_parent(tmp_path):
    """A PR base is the target branch, never the branch's own previous commit.

    The raise is in the branch's FIRST commit, then an unrelated commit sits on
    top, so ``HEAD^`` (the branch's previous commit) already carries the raise.
    A guard comparing against ``HEAD^`` passes; only the actual base branch
    (``origin/main``) catches the loosening. This is the FAR-2699 follow-up:
    ``github.event.before`` on a pull_request synchronize names the branch's
    previous head, which the old chain preferred over the base branch.

    Both env vars are set to the values a real ``pull_request`` run supplies:
    ``GITHUB_BASE_REF=main`` AND ``RATCHET_BASE_REV`` = the branch's previous head.
    Setting ``RATCHET_BASE_REV`` is what makes this fail against a guard that
    prefers the push hint; only making ``GITHUB_BASE_REF`` authoritative passes.
    """
    repo = _make_repo(tmp_path)
    origin_main = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_baseline(repo, "a.py\t9\nb.py\t2\n")
    branch_previous_head = _commit_all(repo, "raise a.py on the feature branch")
    (repo / "unrelated.txt").write_text("later\n", encoding="utf-8")
    _commit_all(repo, "unrelated tip commit so HEAD^ is not the base")
    _git(repo, "update-ref", "refs/remotes/origin/main", origin_main)

    proc = _run_counted(
        repo,
        extra_env={"GITHUB_BASE_REF": "main", "RATCHET_BASE_REV": branch_previous_head},
    )

    assert proc.returncode == 1, proc.stderr
    assert "origin/main" in proc.stderr
    assert "9 > 1" in proc.stderr


def test_end_to_end_origin_base_beats_the_merge_ref_first_parent(tmp_path):
    """A merge-ref PR checkout compares against the target branch, not HEAD^.

    Simulates ``actions/checkout``'s pull_request merge commit (two parents)
    where main advanced after the PR branched. ``fetch-depth: 0`` fetches
    ``origin/main``, which names the target branch; the merge ref's first parent
    is only a snapshot taken when GitHub minted that commit. The old chain
    preferred ``HEAD^``, so the failure named the wrong base. No local ``main``
    branch is left, so ``origin/main`` is the only route to the base.
    """
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_baseline(repo, "a.py\t9\nb.py\t2\n")
    _commit_all(repo, "raise a.py on the feature branch")
    _git(repo, "checkout", "-q", "main")
    (repo / "main-only.txt").write_text("advanced\n", encoding="utf-8")
    advanced_main = _commit_all(repo, "advance main after the PR branched")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")
    _git(repo, "update-ref", "refs/remotes/origin/main", advanced_main)
    _git(repo, "checkout", "-q", "--detach")
    _git(repo, "branch", "-D", "main")

    proc = _run_counted(repo, extra_env={"GITHUB_BASE_REF": "main"})

    assert proc.returncode == 1, proc.stderr
    assert "origin/main" in proc.stderr
    assert "HEAD^ (first parent" not in proc.stderr
    assert "9 > 1" in proc.stderr


def test_resolve_base_ignores_the_push_hint_when_github_base_ref_is_set(tmp_path, monkeypatch):
    """``GITHUB_BASE_REF`` is authoritative; the push hint never overrides it.

    On a pull_request event both env vars can be present, and the hint names the
    branch's own previous head - not a base. The guard must ignore it whenever
    ``GITHUB_BASE_REF`` is set, so correctness does not depend on the workflow
    blanking the hint.
    """
    repo = _make_repo(tmp_path)
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _commit_all(repo, "a second commit so HEAD^ exists")
    _git(repo, "branch", "release")
    monkeypatch.setenv("GITHUB_BASE_REF", "release")
    monkeypatch.setenv("RATCHET_BASE_REV", "HEAD")

    rev, why = mod._resolve_base(repo, None)

    assert rev == "release"
    assert "GITHUB_BASE_REF" in why


def test_resolve_base_uses_a_local_base_ref_when_origin_is_absent(tmp_path, monkeypatch):
    """A fetched ``origin/<base>`` is preferred, but a local ``<base>`` still works."""
    repo = _make_repo(tmp_path)
    _git(repo, "branch", "release")
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _commit_all(repo, "a second commit so HEAD^ exists")
    monkeypatch.delenv("RATCHET_BASE_REV", raising=False)
    monkeypatch.setenv("GITHUB_BASE_REF", "release")

    rev, why = mod._resolve_base(repo, None)

    assert rev == "release"
    assert "GITHUB_BASE_REF" in why


def test_resolve_base_falls_through_an_unfetched_base_ref_to_head_parent(tmp_path, monkeypatch):
    """An unfetched base ref falls through to HEAD^, never the push hint.

    ``actions/checkout`` at the default depth does not always create
    ``origin/<base>``; aborting here would turn a fetch gap into a red PR. It
    must fall through to ``HEAD^`` and, crucially, NOT back to
    ``RATCHET_BASE_REV``: on a pull_request event that hint is the branch's own
    previous head, so using it would silently compare the PR against itself.
    """
    repo = _make_repo(tmp_path)
    (repo / "later.txt").write_text("later\n", encoding="utf-8")
    _commit_all(repo, "a second commit so HEAD^ exists")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setenv("RATCHET_BASE_REV", tip)  # resolves, but must be ignored
    monkeypatch.setenv("GITHUB_BASE_REF", "release")  # never fetched

    rev, why = mod._resolve_base(repo, None)

    assert rev == "HEAD^"
    assert "previous commit" in why


def test_end_to_end_no_resolvable_base_fails_closed(tmp_path):
    """Nothing resolvable (no base, no PR context, no parent) still fails closed."""
    repo = _make_repo(tmp_path)

    proc = _run_script(repo)

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "no base revision could be resolved" in proc.stderr


# --- all-ratchets (default) mode ------------------------------------------
def test_end_to_end_all_ratchets_unchanged_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)

    proc = _run_script(repo, "--base", "HEAD")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_all_ratchets_new_file_brand_entry_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "new_brand.py", "legacy\n")
    _write_file(repo, BASELINE, "a.md\t1\nnew_brand.py\t1\n")
    _commit_all(repo, "add a new file and baseline its occurrence")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_all_ratchets_existing_file_brand_entry_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "existing.py", "clean\n")
    _commit_all(repo, "add existing.py to the tree with no baseline entry")
    _write_file(repo, BASELINE, "a.md\t1\nexisting.py\t2\n")
    _commit_all(repo, "grant existing.py a brand allowance")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[brand-consistency]" in proc.stderr
    assert "ADDED" in proc.stderr
    assert "existing.py" in proc.stderr


def test_end_to_end_all_ratchets_flags_a_loosened_ratchet_by_name(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "scripts/run_vulture.py", 'cmd = ["vulture", "--min-confidence", "70"]\n')
    _commit_all(repo, "loosen vulture")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[vulture-confidence]" in proc.stderr
    assert "RAISED" in proc.stderr


def test_end_to_end_sonar_issue_baseline_raise_fails_naming_it(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, "sonar-issue-baseline.json", '{"bug": 0, "vulnerability": 0, "code_smell": 1}\n')
    _commit_all(repo, "raise the tolerated Sonar code-smell baseline")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[sonar-issue-baseline]" in proc.stderr
    assert "code_smell" in proc.stderr
    assert "raised from 0 to 1" in proc.stderr


def test_end_to_end_all_ratchets_missing_file_fails_closed_naming_it(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    (repo / ".semgrepignore").unlink()

    proc = _run_script(repo, "--base", "HEAD")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "[semgrepignore]" in proc.stderr
    assert "missing from the working tree" in proc.stderr


def test_end_to_end_all_ratchets_unparseable_file_fails_closed_naming_it(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, ".gitleaks.toml", "this is not = valid [ toml\n")
    _commit_all(repo, "break gitleaks config")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "[gitleaks-allowlist-paths]" in proc.stderr
    assert "not valid TOML" in proc.stderr


def test_end_to_end_all_ratchets_introduced_ratchet_passes_with_notice(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path, omit=".trivyignore")
    _write_file(repo, ".trivyignore", "# header\n")
    _commit_all(repo, "introduce the trivyignore ratchet")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "introduces the ratchet" in proc.stderr
    assert "[trivyignore]" in proc.stderr


def test_end_to_end_read_credential_added_route_fails_naming_it(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_LOOSENED)
    _commit_all(repo, "add a non-mk_ read to the allowlist")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "ADDED" in proc.stderr
    assert "/api/v1/extra" in proc.stderr


def test_end_to_end_read_credential_removed_route_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_TIGHTENED)
    _commit_all(repo, "remove a read from the allowlist")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_read_credential_kind_change_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_KIND_CHANGED)
    _commit_all(repo, "change an allowlisted route's credential kind")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "CHANGED" in proc.stderr


def test_end_to_end_read_credential_header_drift_fails_closed(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_STALE_HEADER)
    _commit_all(repo, "add an entry without updating the frozen header")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr


def test_end_to_end_approved_justified_addition_passes_with_evidence(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_ADDED)
    _commit_all(repo, "add a justified human-only admin read")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 0, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert f"ALLOWED ADDED jwt_only GET /api/v1/extra via PR approval label {APPROVAL_LABEL} for PR #{APPROVAL_PR}; owner security-team" in proc.stderr


def test_end_to_end_approved_justified_addition_via_workflow_input_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_ADDED)
    _commit_all(repo, "add a justified human-only admin read")

    proc = _run_script(
        repo,
        "--base",
        "HEAD^",
        extra_env={mod.READ_CREDENTIAL_APPROVAL_ENV_VAR: _env_marker((APPROVAL_PR, ["GET /api/v1/extra"]))},
    )

    assert proc.returncode == 0, proc.stderr
    assert "ALLOWED ADDED jwt_only GET /api/v1/extra" in proc.stderr
    assert f"{mod.READ_CREDENTIAL_APPROVAL_ENV_VAR} approval marker for PR #{APPROVAL_PR}" in proc.stderr
    assert f"PR label {APPROVAL_LABEL}" not in proc.stderr


def test_end_to_end_workflow_input_for_another_route_does_not_approve_this_one(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_ADDED)
    _commit_all(repo, "add a justified human-only admin read")

    proc = _run_script(
        repo,
        "--base",
        "HEAD^",
        extra_env={mod.READ_CREDENTIAL_APPROVAL_ENV_VAR: _env_marker((APPROVAL_PR, ["GET /api/v1/other"]))},
    )

    assert proc.returncode == 1, proc.stderr
    assert "ADDED jwt_only GET /api/v1/extra" in proc.stderr


def test_end_to_end_unapproved_justified_addition_fails_with_path_guidance(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_ADDED)
    _commit_all(repo, "add a human-only admin read without approval")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "ADDED jwt_only GET /api/v1/extra" in proc.stderr
    assert APPROVAL_LABEL in proc.stderr
    assert "owner" in proc.stderr


def test_end_to_end_approved_addition_missing_owner_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_ADDED_LEGACY)
    _commit_all(repo, "add an approved four-field entry without an owner")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "ADDED jwt_only GET /api/v1/extra" in proc.stderr
    assert "missing the named owner" in proc.stderr


def test_end_to_end_approved_addition_stale_header_fails_closed(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_STALE_HEADER)
    _commit_all(repo, "add an approved entry without updating the frozen header")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr


def test_end_to_end_approved_addition_inconsistent_header_arithmetic_fails_closed(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_BAD_ARITHMETIC)
    _commit_all(repo, "add an approved entry with inconsistent four-way counts")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "frozen header is inconsistent" in proc.stderr


def test_end_to_end_malformed_event_payload_fails_closed_even_with_justified_addition(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_JUSTIFIED_ADDED)
    _commit_all(repo, "add a justified human-only admin read")
    event_path = _write_event_file(tmp_path, "not json")

    proc = _run_script(
        repo,
        "--base",
        "HEAD^",
        extra_env={"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": event_path},
    )

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "not valid JSON" in proc.stderr


def test_end_to_end_kind_change_fails_even_with_approval(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_KIND_CHANGED)
    _commit_all(repo, "change an allowlisted route's credential kind")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "CHANGED GET /api/v1/a: kind jwt_only -> shared_secret" in proc.stderr


def test_end_to_end_non_scim_shared_secret_addition_fails_even_with_approval(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_NON_SCIM_SHARED_ADDED_OWNED)
    _commit_all(repo, "add a shared-secret route outside SCIM")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "ADDED shared_secret GET /api/v1/extra" in proc.stderr
    assert "cannot be approved" in proc.stderr


def test_end_to_end_scim_shared_secret_addition_passes_with_approval(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_SCIM_ADDED_OWNED)
    _commit_all(repo, "add a sanctioned SCIM shared-secret read")
    env = _pr_labels_env(tmp_path, APPROVAL_LABEL)

    proc = _run_script(repo, "--base", "HEAD^", extra_env=env)

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


# --- reviewed rename map (end-to-end) --------------------------------------
def test_end_to_end_valid_rename_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, BASELINE, "b.md\t1\n")
    _write_renames(repo, [_rename_mapping_entry("brand-consistency", "a.md", "b.md")])
    _commit_all(repo, "rename brand baseline entry a.md to b.md")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_rename_with_increased_count_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, BASELINE, "b.md\t2\n")
    _write_renames(repo, [_rename_mapping_entry("brand-consistency", "a.md", "b.md")])
    _commit_all(repo, "rename a.md to b.md while raising the count")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[brand-consistency]" in proc.stderr
    assert "RAISED" in proc.stderr
    assert "b.md" in proc.stderr
    assert "2 > 1" in proc.stderr


def test_end_to_end_route_rename_with_same_kind_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_RENAMED)
    _write_renames(repo, [_rename_mapping_entry("read-credential-allowlist", "GET /api/v1/a", "GET /api/v1/renamed")])
    _commit_all(repo, "rename an allowlisted read route")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_route_rename_with_changed_kind_still_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_RENAMED_KIND)
    _write_renames(repo, [_rename_mapping_entry("read-credential-allowlist", "GET /api/v1/a", "GET /api/v1/renamed")])
    _commit_all(repo, "rename an allowlisted read route and change its kind")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert "CHANGED" in proc.stderr
    assert "jwt_only -> shared_secret" in proc.stderr


def test_end_to_end_inherited_retired_rename_mapping_is_ignored(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, f"{ARCH}/audit_coverage_baseline.txt", "new.py:g\n")
    _write_renames(repo, [_rename_mapping_entry("audit-coverage", "old.py:f", "new.py:g")])
    _commit_all(repo, "base already carries the landed rename map")
    _write_file(repo, "later.txt", "later\n")
    _commit_all(repo, "unrelated later commit")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_end_to_end_new_mapping_whose_old_key_is_missing_base_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, f"{ARCH}/audit_coverage_baseline.txt", "new.py:g\n")
    _write_renames(repo, [_rename_mapping_entry("audit-coverage", "old.py:f", "new.py:g")])
    _commit_all(repo, "add a new baseline key with a claimed rename")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "missing from the base baseline" in proc.stderr


def test_end_to_end_malformed_base_file_is_skipped_with_a_loud_warning(tmp_path):
    """An unreadable BASE is not this change's defect: warn, skip, pass.

    The base header claims 1 jwt_only entry but the file declares 2 - exactly
    the shape that blocked PR #3461. The working tree at the tip is valid, so
    the only unreadable file is the base's, and the run must succeed with a
    warning that names the ratchet and the base revision.
    """
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_STALE_HEADER)
    bad_base = _commit_all(repo, "commit a malformed allowlist header (the base)")
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_BASE)
    _commit_all(repo, "restore the allowlist in the working tree")

    proc = _run_script(repo, "--base", bad_base)

    assert proc.returncode == 0, proc.stderr
    assert "FAILED CLOSED" not in proc.stderr
    assert "WARNING" in proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr
    assert bad_base in proc.stderr
    assert "SKIPPED" in proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr
    assert "1 skipped: unreadable base" in proc.stderr


def test_end_to_end_malformed_working_tree_fails_closed_even_when_the_base_is_also_malformed(tmp_path):
    """The base tolerance must never swallow a working-tree defect."""
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_STALE_HEADER)
    _commit_all(repo, "commit a malformed allowlist header (the base)")
    _write_file(repo, READ_CREDENTIAL_ALLOWLIST, _READ_CREDENTIAL_BAD_ARITHMETIC)
    _commit_all(repo, "introduce a differently malformed working-tree allowlist")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "[read-credential-allowlist]" in proc.stderr


@pytest.mark.skipif(
    not (REPO_ROOT / "scripts" / "ratchet-renames.json").is_file(),
    reason="checked-in rename map is not present in this checkout",
)
def test_real_branch_guard_passes_against_origin_main():
    """The real branch's check rename sweep passes the guard against its main base.

    The comparison base is the merge base of ``origin/main`` and ``HEAD``: on
    CI's merge-ref checkout that is ``origin/main`` itself, while on a local PR
    branch that sits behind a moved ``origin/main`` it is the branch point, so
    unrelated main-side baseline edits are not misread as branch loosenings.
    """
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/main^{commit}"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout=30,
    )
    if probe.returncode != 0:
        pytest.skip("origin/main is not available in this checkout")
    base_probe = subprocess.run(
        ["git", "merge-base", "origin/main", "HEAD"],  # noqa: S607
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout=30,
    )
    base = base_probe.stdout.strip() if base_probe.returncode == 0 else ""
    if not base:
        pytest.skip("origin/main has no merge base with HEAD in this checkout")
    proc = subprocess.run(  # noqa: S603 - test helper, fixed argv (real script under test)
        [sys.executable, str(script_path), "--base", base],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout=120,
        env=_clean_env(),
    )

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


# ---------------------------------------------------------------------------
# ESLint no-explicit-any suppression baseline (FAR-3184)
# ---------------------------------------------------------------------------
def test_eslint_baseline_constant_ignores_comments_and_parses_the_value():
    text = "// const BASELINE = 99\n/*\n * const BASELINE = 99\n */\nconst BASELINE = 7 // current\n"

    assert mod._parse_eslint_baseline_constant(text, source="t") == 7


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("const OTHER = 1\n", "expected exactly one"),
        ("const BASELINE = 1\nconst BASELINE = 2\n", "expected exactly one"),
        ("const BASELINE = 9.5\n", "not a non-negative integer"),
        ('const BASELINE = "905"\n', "not a non-negative integer"),
    ],
)
def test_eslint_baseline_constant_rejects_missing_duplicate_or_non_integer(text, match):
    with pytest.raises(mod.RatchetError, match=match):
        mod._parse_eslint_baseline_constant(text, source="t")


def test_eslint_suppression_counts_reads_files_and_treats_a_ruleless_entry_as_zero():
    text = json.dumps(
        {
            "src/a.spec.ts": {"@typescript-eslint/no-explicit-any": {"count": 3}},
            "src/empty.spec.ts": {},
        }
    )

    assert mod._parse_eslint_suppression_counts(text, source="t") == {"src/a.spec.ts": 3, "src/empty.spec.ts": 0}


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("not json\n", "not valid JSON"),
        ("[]\n", "expected a JSON object"),
        ('{"": {}}\n', "non-empty file path"),
        ('{"src/a.ts": []}\n', "must be an object keyed by rule"),
        ('{"src/a.ts": {"no-unused-vars": {"count": 1}}}\n', "only"),
        ('{"src/a.ts": {"@typescript-eslint/no-explicit-any": 3}}\n', "must be an object with a 'count'"),
        ('{"src/a.ts": {"@typescript-eslint/no-explicit-any": {"count": "3"}}}\n', "non-negative integer"),
        ('{"src/a.ts": {"@typescript-eslint/no-explicit-any": {"count": -1}}}\n', "non-negative integer"),
        ('{"src/a.ts": {"@typescript-eslint/no-explicit-any": {"count": true}}}\n', "non-negative integer"),
    ],
    ids=[
        "not-json",
        "not-an-object",
        "empty-file-key",
        "rules-not-an-object",
        "unexpected-rule",
        "entry-not-an-object",
        "count-not-an-int",
        "negative-count",
        "boolean-count",
    ],
)
def test_eslint_suppression_counts_rejects_malformed_payloads(text, match):
    with pytest.raises(mod.RatchetError, match=match):
        mod._parse_eslint_suppression_counts(text, source="t")


def test_parse_eslint_suppression_ratchet_requires_both_files():
    with pytest.raises(mod.RatchetError, match="missing eslint suppression ratchet"):
        mod._parse_eslint_suppression_ratchet({ESLINT_SCRIPT: _eslint_script(1)}, source="t")


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("src/a.ts", "frontend/src/a.ts"),
        ("./src/a.ts", "frontend/src/a.ts"),
        ("/src/a.ts", "frontend/src/a.ts"),
        ("frontend/src/a.ts", "frontend/src/a.ts"),
        ("src\\a.ts", "frontend/src/a.ts"),
    ],
)
def test_frontend_repo_path_normalises_suppression_keys(key, expected):
    assert mod._frontend_repo_path(key) == expected


def test_ratchet_source_label_keeps_a_base_revision_suffix():
    assert mod._ratchet_source_label("frontend/a@origin/main", "frontend/a") == "frontend/a@origin/main"
    assert mod._ratchet_source_label("frontend/a", "frontend/a") == "frontend/a"


def test_ratchet_without_a_parser_fails_closed():
    ratchet = mod.Ratchet(
        key="broken",
        path="broken.txt",
        description="test fixture with no parser",
        parse=None,
        loosenings=lambda base, current: [],
    )

    with pytest.raises(mod.RatchetError, match="no parser configured"):
        mod._parse_ratchet_texts(ratchet, {"broken.txt": ""}, source="broken.txt")


def test_attribution_git_failures_fail_closed(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)

    with pytest.raises(mod.RatchetError, match="could not list changed files"):
        mod._diff_name_only(repo, "does-not-exist-xyz", "HEAD")
    with pytest.raises(mod.RatchetError, match="could not determine the merge base"):
        mod._merge_base(repo, "does-not-exist-xyz", "HEAD")
    with pytest.raises(mod.RatchetError, match="could not compare"):
        mod._is_ancestor(repo, "does-not-exist-xyz", "HEAD")
    with pytest.raises(mod.RatchetError, match="could not read the parents"):
        mod._commit_parents(repo, "does-not-exist-xyz")


def test_eslint_raised_baseline_without_file_growth_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_file(repo, ESLINT_SCRIPT, _eslint_script(2))
    _commit_all(repo, "raise BASELINE without growing a file's suppression count")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 1, proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "no per-file suppression-count growth" in proc.stderr


def test_eslint_raised_baseline_without_a_base_side_change_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot with no base-side change to the file")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 1, proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "frontend/src/a.spec.ts" in proc.stderr
    assert "not changed on the base side" in proc.stderr


def test_eslint_re_snapshot_attributable_to_a_base_side_change_passes_with_evidence(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    merge_base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot main's new any")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "feature")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 0, proc.stderr
    assert "ATTRIBUTED src/a.spec.ts: suppression count 1 -> 2" in proc.stderr
    assert "base-side change to frontend/src/a.spec.ts" in proc.stderr
    assert f"merge base {merge_base[:12]}" in proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_eslint_raised_baseline_in_a_file_the_pr_touches_fails(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "raise the baseline in a file this PR touches")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = another as any\n")
    _commit_all(repo, "main also changes the same file")
    _git(repo, "checkout", "-q", "feature")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 1, proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "this change touches" in proc.stderr
    assert "frontend/src/a.spec.ts" in proc.stderr


def test_eslint_lowered_baseline_passes(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=0, counts={"src/a.spec.ts": 0})
    _commit_all(repo, "lower the no-explicit-any baseline")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 0, proc.stderr
    assert "none of the checked ratchets is loosened" in proc.stderr


def test_eslint_raised_baseline_above_per_file_growth_fails_as_added_headroom(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=3, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "raise BASELINE beyond the attributable growth")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "feature")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 1, proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "headroom" in proc.stderr


def test_eslint_re_snapshot_attributable_through_a_pull_request_merge_commit(tmp_path):
    """A pull_request checkout is a merge commit: first parent base, second PR."""
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot main's new any")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "-b", "merge-ref", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "GitHub pull_request merge commit", "feature")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 0, proc.stderr
    assert "ATTRIBUTED src/a.spec.ts: suppression count 1 -> 2" in proc.stderr


def test_eslint_re_snapshot_attributable_when_the_pr_branch_merged_main(tmp_path):
    """A branch that merged main itself has the parents reversed; ancestry decides."""
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot main's new any")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main into feature", "main")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 0, proc.stderr
    assert "ATTRIBUTED src/a.spec.ts: suppression count 1 -> 2" in proc.stderr


def test_eslint_re_snapshot_attributable_when_the_pr_branch_merged_main_and_ci_uses_the_merge_ref(tmp_path):
    """A branch that merged main, wrapped in GitHub's pull_request merge ref.

    The merge ref's first parent is main and its second parent is the branch
    tip, which is itself a merge of main. The merge base collapses onto the base
    tip, so the fork point must be recovered past the branch-side merge.
    """
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot main's new any")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main into feature", "main")
    _git(repo, "checkout", "-q", "-b", "merge-ref", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "GitHub pull_request merge ref", "feature")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "ATTRIBUTED src/a.spec.ts: suppression count 1 -> 2" in proc.stderr


def test_eslint_re_snapshot_attributable_when_main_advances_after_the_pr_branch_merged_main(tmp_path):
    """Main advancing past a branch-side merge must not flip the merge parents."""
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot main's new any")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main into feature", "main")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, "main.txt", "another main change\n")
    _commit_all(repo, "main advances after the branch merged it")
    _git(repo, "checkout", "-q", "feature")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 0, proc.stderr
    assert "ATTRIBUTED src/a.spec.ts: suppression count 1 -> 2" in proc.stderr


def test_eslint_rise_introduced_in_a_branch_side_merge_commit_is_raised(tmp_path):
    """A branch-side merge commit's own edits belong to the PR side."""
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_file(repo, "feature.txt", "feature work\n")
    _commit_all(repo, "unrelated feature work")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "main gains an any and re-snapshots")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\nconst other = another as any\n")
    _write_eslint_ratchet(repo, baseline=3, counts={"src/a.spec.ts": 3})
    _commit_all(repo, "merge main and add another suppression")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 1, proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "RAISED src/a.spec.ts" in proc.stderr
    assert "this change touches" in proc.stderr


def test_eslint_re_snapshot_attributable_when_main_advances_after_the_pull_request_merge_ref(tmp_path):
    """Main advancing past the merge ref's first parent must not flip the parents."""
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "re-snapshot main's new any")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, ESLINT_SOURCE, "const value = something as any\n")
    _commit_all(repo, "main gains an explicit any in a.spec.ts")
    _git(repo, "checkout", "-q", "-b", "merge-ref", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "GitHub pull_request merge ref", "feature")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, "main.txt", "another main change\n")
    _commit_all(repo, "main advances after the merge ref")
    _git(repo, "checkout", "-q", "merge-ref")

    proc = _run_script(repo, "--base", "main")

    assert proc.returncode == 0, proc.stderr
    assert "ATTRIBUTED src/a.spec.ts: suppression count 1 -> 2" in proc.stderr


def test_branch_fork_point_walks_past_a_merge_of_the_base(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    fork_point = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", "feature")
    _write_file(repo, "feature.txt", "feature\n")
    _commit_all(repo, "feature work")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, "main.txt", "main\n")
    _commit_all(repo, "main moves on")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge main into feature", "main")
    feature_tip = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert mod._branch_fork_point(repo, feature_tip, "main") == fork_point


def test_first_branch_parent_falls_back_to_the_first_parent_when_all_are_base_side(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    root = _git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert mod._first_branch_parent(repo, (root, head), "main") == root


def test_branch_fork_point_fails_closed_at_a_root_commit_without_an_ancestor(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    root = _git(repo, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "--orphan", "unrelated")
    _git(repo, "commit", "-q", "-m", "unrelated root")

    with pytest.raises(mod.RatchetError, match="root commit"):
        mod._branch_fork_point(repo, root, "HEAD")


def test_merge_parent_sides_falls_back_to_github_parent_order_when_the_base_is_unrelated(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side-a")
    _write_file(repo, "side-a.txt", "a\n")
    _commit_all(repo, "side a")
    side_a = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "side-b")
    _write_file(repo, "side-b.txt", "b\n")
    _commit_all(repo, "side b")
    side_b = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "side-a")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side-b", "side-b")
    _git(repo, "checkout", "-q", "main")
    _write_file(repo, "later.txt", "later\n")
    _commit_all(repo, "advance main on an unrelated line")
    _git(repo, "checkout", "-q", "side-a")

    assert mod._merge_parent_sides(repo, "main") == (side_b, side_a)


def test_eslint_base_missing_companion_file_is_skipped_with_a_warning(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _git(repo, "rm", "-q", ESLINT_SUPPRESSIONS)
    base_sha = _commit_all(repo, "base revision missing the suppressions snapshot")
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "add the suppressions snapshot back")

    proc = _run_script(repo, "--base", base_sha)

    assert proc.returncode == 0, proc.stderr
    assert "WARNING" in proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "SKIPPED" in proc.stderr


def test_eslint_ratchet_introduced_here_passes_with_notice(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path, omit=(ESLINT_SCRIPT, ESLINT_SUPPRESSIONS))
    _write_eslint_ratchet(repo, baseline=2, counts={"src/a.spec.ts": 2})
    _commit_all(repo, "introduce the eslint suppression ratchet")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 0, proc.stderr
    assert "introduces the ratchet" in proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr


def test_eslint_malformed_working_tree_fails_closed(tmp_path):
    repo = _make_all_ratchets_repo(tmp_path)
    _write_file(repo, ESLINT_SUPPRESSIONS, "not json\n")
    _commit_all(repo, "break the suppressions snapshot")

    proc = _run_script(repo, "--base", "HEAD^")

    assert proc.returncode == 1, proc.stderr
    assert "FAILED CLOSED" in proc.stderr
    assert "[eslint-suppression-baseline]" in proc.stderr
    assert "not valid JSON" in proc.stderr


# ---------------------------------------------------------------------------
# merge-validate.yml workflow contract: the wiring that feeds the resolver
# ---------------------------------------------------------------------------
def _ratchet_guard_step() -> dict:
    """The merge train step that runs the FAR-2699 ratchet guard."""
    workflow = yaml.safe_load(VALIDATE_WORKFLOW.read_text(encoding="utf-8"))
    for job in workflow["jobs"].values():
        for step in job.get("steps") or []:
            if "run_check_ratchet_baseline.py" in (step.get("run") or ""):
                return step
    raise AssertionError("merge-validate.yml has no step that runs scripts/run_check_ratchet_baseline.py")


def test_merge_train_feeds_the_ratchet_guard_the_train_base():
    """The guard must compare against the train's base, never the branch's HEAD^.

    The merge train validates a branch composed of squash commits of admitted
    PRs, so ``HEAD^`` is another PR's tree rather than the comparison base -
    exactly the FAR-2699 failure in which a loosened shrink-only baseline still
    passes. The step therefore names the base explicitly with
    ``--base "origin/${TRAIN_BASE_REF}"`` (the ``base_ref`` input) and fetches
    it first, because a fresh checkout of the train branch need not have an
    ``origin/main`` remote-tracking ref.
    """
    step = _ratchet_guard_step()
    env = step.get("env")
    assert isinstance(env, dict), "the ratchet guard step has no env mapping"
    assert env.get("TRAIN_BASE_REF") == "${{ inputs.base_ref }}"
    run = step.get("run") or ""
    assert '--base "origin/${TRAIN_BASE_REF}"' in run
    assert "git fetch" in run


def test_merge_validate_declares_the_read_credential_approval_input_fail_closed():
    """Both triggers declare an optional per-PR/per-route string marker, defaulting empty."""
    workflow = yaml.safe_load(VALIDATE_WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict), "merge-validate.yml has no trigger mapping"
    for trigger_name in ("workflow_call", "workflow_dispatch"):
        inputs = triggers[trigger_name].get("inputs")
        assert isinstance(inputs, dict), f"{trigger_name} declares no inputs"
        assert "approved_read_credential_addition" in inputs, f"{trigger_name} is missing approved_read_credential_addition"
        definition = inputs["approved_read_credential_addition"]
        assert definition.get("type") == "string"
        assert definition.get("required") is False
        assert "default" in definition, "the approval input must declare a default"
        assert not definition["default"], "the approval input must default empty (shrink-only)"
        description = definition.get("description") or ""
        assert "pr" in description, "the input must document the per-PR marker shape"
        assert "routes" in description, "the input must document the per-route marker shape"


def test_merge_train_passes_the_read_credential_approval_input_to_the_guard():
    """The caller input reaches the guard through the documented env var."""
    step = _ratchet_guard_step()
    env = step.get("env")
    assert isinstance(env, dict)
    assert env.get("RATCHET_READ_CREDENTIAL_ADDITION_APPROVED") == "${{ inputs.approved_read_credential_addition }}"
