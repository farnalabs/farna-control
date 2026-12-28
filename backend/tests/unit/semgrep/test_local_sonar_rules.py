"""Tests for the local Sonar-mirror checks (FAR-3617).

Covers the super-linear semgrep rule against the real patterns from PR 4677
(agentEditorForm.ts slugify) and its clean fixture, the AST-based duplicate
string-literal checker against the PR 4676 fixture (run_check_migration_heads.py
repeated git flags), its thresholds and Sonar S1192 exemptions, and the
changed-files wrapper that wires the checks into the pre-push stage.
"""

from __future__ import annotations

import re
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest
import yaml

for _parent in Path(__file__).resolve().parents:
    _wrapper = _parent / "scripts" / "run_semgrep_local_rules.py"
    _validator = _parent / "scripts" / "run_validate_semgrep_rules.py"
    if _wrapper.exists() and _validator.exists():
        break
else:
    raise RuntimeError("Could not find semgrep local rules scripts")

REPO_ROOT = Path(__file__).resolve().parents[4]
RULE_DIR = REPO_ROOT / ".semgrep"
FIXTURE_DIR = RULE_DIR / "tests"

_loader = SourceFileLoader("run_semgrep_local_rules", str(_wrapper))
wrapper = module_from_spec(spec_from_loader(_loader.name, _loader))
assert wrapper is not None
sys.modules[_loader.name] = wrapper
_loader.exec_module(wrapper)

_vloader = SourceFileLoader("run_validate_semgrep_rules_for_local_test", str(_validator))
validator = module_from_spec(spec_from_loader(_vloader.name, _vloader))
assert validator is not None
sys.modules[_vloader.name] = validator
_vloader.exec_module(validator)


def _rule_pattern(filename: str, rule_id: str) -> str:
    document = yaml.safe_load((RULE_DIR / filename).read_text(encoding="utf-8"))
    rule = next(item for item in document["rules"] if item["id"] == rule_id)
    return rule["patterns"][0]["pattern-regex"]


def _fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def _literal_source(count: int, literal: str) -> str:
    return "".join(f'value_{index} = "{literal}"\n' for index in range(count))


def test_rule_files_pass_shape_validation() -> None:
    assert validator.check_file(RULE_DIR / "super-linear-regex.yml") is None


def test_super_linear_rule_fires_on_pr4677_slugify_patterns() -> None:
    pattern = _rule_pattern("super-linear-regex.yml", "super-linear-regex-suffix-quantifier")
    fixture = _fixture("super-linear-regex-pr4677.ts")

    matches = list(re.finditer(pattern, fixture))

    assert len(matches) == 2
    assert any("-+$" in match.group(0) for match in matches)


def test_super_linear_rule_does_not_fire_on_clean_fixture() -> None:
    pattern = _rule_pattern("super-linear-regex.yml", "super-linear-regex-suffix-quantifier")
    fixture = _fixture("super-linear-regex-clean.ts")

    assert "[^a-z0-9]+" in fixture
    assert re.search(pattern, fixture) is None


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("s.replace(/^-+|-+$/g, '')", True),
        ("s.replace(/-+$/, '')", True),
        ("s.replace(/^-+$/, '')", False),
        ("s.replace(/[^a-z0-9]+/g, '-')", False),
        ("s.match(/^[a-z]+$/)", False),
    ],
)
def test_super_linear_rule_anchored_vs_unanchored(snippet: str, expected: bool) -> None:
    pattern = _rule_pattern("super-linear-regex.yml", "super-linear-regex-suffix-quantifier")

    assert bool(re.search(pattern, snippet)) is expected


def test_duplicate_literal_checker_fires_on_pr4676_fixture() -> None:
    findings = wrapper.find_duplicate_string_literals(
        _fixture("duplicate-string-literal-pr4676.py"),
        "scripts/run_check_migration_heads.py",
    )

    assert len(findings) == 1
    assert "scripts/run_check_migration_heads.py" in findings[0]
    assert "'--name-only'" in findings[0]
    assert "3 times" in findings[0]
    assert "MERGE_HEAD" not in findings[0]


def test_duplicate_literal_checker_does_not_fire_on_clean_fixture() -> None:
    fixture = _fixture("duplicate-string-literal-clean.py")

    assert "DIFF_FILTER_ACMR" in fixture
    assert not wrapper.find_duplicate_string_literals(fixture, "scripts/clean.py")


def test_duplicate_literal_checker_requires_three_occurrences_and_min_length() -> None:
    assert not wrapper.find_duplicate_string_literals(_literal_source(2, "repeat-me"), "x.py")
    three = wrapper.find_duplicate_string_literals(_literal_source(3, "repeat-me"), "x.py")
    assert len(three) == 1
    assert not wrapper.find_duplicate_string_literals(_literal_source(3, "a-b-c"), "x.py")
    at_threshold = wrapper.find_duplicate_string_literals(_literal_source(3, "ab-cde"), "x.py")
    assert len(at_threshold) == 1


@pytest.mark.parametrize("literal", ["repeated_value", "degraded", "Runner123"])
def test_duplicate_literal_checker_ignores_word_only_literal(literal: str) -> None:
    assert not wrapper.find_duplicate_string_literals(_literal_source(4, literal), "x.py")


def test_duplicate_literal_checker_merges_single_and_double_quotes() -> None:
    source = 'a = "--flag"\nb = \'--flag\'\nc = "--flag"\n'

    findings = wrapper.find_duplicate_string_literals(source, "x.py")

    assert len(findings) == 1
    assert "'--flag'" in findings[0]
    assert "3 times" in findings[0]


def test_duplicate_literal_checker_ignores_docstrings_comments_and_decorators() -> None:
    source = '"""repeat-me"""\n\n# repeat-me\n# repeat-me\n# repeat-me\n@decorate("repeat-me")\ndef first() -> None:\n    """repeat-me"""\n\n@decorate("repeat-me")\ndef second() -> None:\n    """repeat-me"""\n\n@decorate("repeat-me")\nclass Third:\n    """repeat-me"""\n'

    assert not wrapper.find_duplicate_string_literals(source, "x.py")


def test_duplicate_literal_checker_ignores_adjacent_string_boundaries() -> None:
    snippet = 'a = "".join(f"one {index}" for index in range(3))\nb = "".join(f"two {index}" for index in range(3))\nc = "".join(f"three {index}" for index in range(3))\n'

    assert not wrapper.find_duplicate_string_literals(snippet, "x.py")


def test_duplicate_literal_checker_ignores_fstring_fragments() -> None:
    source = 'a = f"ticket-to-PR delivery {index} failed"\nb = f"ticket-to-PR delivery {index} cancelled"\nc = f"ticket-to-PR delivery {index} ok"\n'

    assert not wrapper.find_duplicate_string_literals(source, "x.py")


def test_duplicate_literal_checker_ignores_newline_literals() -> None:
    source = 'a = "line1\\nline2"\nb = "line1\\nline2"\nc = "line1\\nline2"\n'

    assert not wrapper.find_duplicate_string_literals(source, "x.py")


def test_duplicate_literal_checker_fails_closed_on_parse_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "broken.py").write_text("def broken(:\n", encoding="utf-8")

    rc = wrapper.check_duplicate_literals(tmp_path, ["broken.py"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "FAILED" in captured.err
    assert "broken.py" in captured.err


def test_duplicate_literal_checker_fails_closed_on_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = wrapper.check_duplicate_literals(tmp_path, ["missing.py"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "FAILED" in captured.err
    assert "missing.py" in captured.err


def test_super_linear_rule_declares_expected_scope_and_message() -> None:
    super_doc = yaml.safe_load((RULE_DIR / "super-linear-regex.yml").read_text(encoding="utf-8"))

    super_rule = super_doc["rules"][0]
    assert super_rule["id"] == "super-linear-regex-suffix-quantifier"
    assert "S8786" in super_rule["message"]
    assert any("frontend/src" in pattern for pattern in super_rule["paths"]["include"])


def test_select_files_partitions_frontend_and_python_sources() -> None:
    changed = [
        "frontend/src/a.ts",
        "frontend/src/a.spec.ts",
        "frontend/src/b.vue",
        "scripts/x.py",
        "backend/src/farna/y.py",
        "backend/tests/test_z.py",
        ".github/scripts/x.py",
    ]

    super_files, duplicate_files = wrapper.select_files(changed)

    assert super_files == ["frontend/src/a.ts", "frontend/src/b.vue"]
    assert duplicate_files == [".github/scripts/x.py", "backend/src/farna/y.py", "scripts/x.py"]


def test_wrapper_noop_when_no_changed_files(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: [])

    rc = wrapper.main([])

    captured = capsys.readouterr()
    assert rc == 0
    assert "nothing to scan" in captured.out


def test_wrapper_noop_when_only_unrelated_files_changed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[Path, str, list[str]]] = []
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: ["README.md"])
    monkeypatch.setattr(wrapper, "_run_rule", lambda repo_root, rule, files: calls.append((repo_root, rule, files)) or 0)

    rc = wrapper.main([])

    captured = capsys.readouterr()
    assert rc == 0
    assert "nothing to scan" in captured.out
    assert not calls


def test_wrapper_runs_each_rule_on_its_changed_family(monkeypatch: pytest.MonkeyPatch) -> None:
    rule_calls: list[tuple[str, list[str]]] = []
    duplicate_calls: list[list[str]] = []
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: ["frontend/src/a.ts", "scripts/x.py"])
    monkeypatch.setattr(wrapper, "_run_rule", lambda repo_root, rule, files: rule_calls.append((rule, files)) or 0)
    monkeypatch.setattr(wrapper, "check_duplicate_literals", lambda repo_root, files: duplicate_calls.append(files) or 0)

    rc = wrapper.main([])

    assert rc == 0
    assert rule_calls == [(wrapper.SUPER_LINEAR_RULE, ["frontend/src/a.ts"])]
    assert duplicate_calls == [["scripts/x.py"]]


def test_wrapper_reports_duplicate_literal_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "scripts" / "dup.py"
    target.parent.mkdir(parents=True)
    target.write_text(_literal_source(3, "repeat-me"), encoding="utf-8")
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: ["scripts/dup.py"])

    rc = wrapper.main(["--repo-root", str(tmp_path)])

    captured = capsys.readouterr()
    assert rc == 1
    assert "repeat-me" in captured.err
    assert "FAILED" in captured.err


def test_wrapper_passes_clean_duplicate_literals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "scripts" / "clean.py"
    target.parent.mkdir(parents=True)
    target.write_text("VALUE = 'only-once-value'\n", encoding="utf-8")
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: ["scripts/clean.py"])

    rc = wrapper.main(["--repo-root", str(tmp_path)])

    assert rc == 0


def test_wrapper_propagates_rule_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: ["frontend/src/a.ts"])
    monkeypatch.setattr(wrapper, "_run_rule", lambda repo_root, rule, files: 1)

    rc = wrapper.main([])

    captured = capsys.readouterr()
    assert rc == 1
    assert "FAILED" in captured.err


def test_wrapper_propagates_duplicate_literal_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(wrapper, "_git_diff_names", lambda repo_root, base: ["scripts/x.py"])
    monkeypatch.setattr(wrapper, "check_duplicate_literals", lambda repo_root, files: 1)

    rc = wrapper.main([])

    captured = capsys.readouterr()
    assert rc == 1
    assert "FAILED" in captured.err


def test_wrapper_fails_closed_on_git_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _raise(repo_root: Path, base: str) -> list[str]:
        raise RuntimeError("bad ref")

    monkeypatch.setattr(wrapper, "_git_diff_names", _raise)

    rc = wrapper.main([])

    captured = capsys.readouterr()
    assert rc == 1
    assert "bad ref" in captured.err


def test_run_rule_command_uses_frozen_uv_and_rule_config(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []

    def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _run)

    rc = wrapper._run_rule(Path(), wrapper.SUPER_LINEAR_RULE, ["frontend/src/a.ts"])

    assert rc == 0
    assert "--frozen" in captured[0]
    assert f"--config={wrapper.SUPER_LINEAR_RULE}" in captured[0]
    assert "frontend/src/a.ts" in captured[0]


def test_run_rule_times_out_and_fails_closed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def _timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=180)

    monkeypatch.setattr(subprocess, "run", _timeout)

    rc = wrapper._run_rule(Path(), wrapper.SUPER_LINEAR_RULE, ["frontend/src/a.ts"])

    captured = capsys.readouterr()
    assert rc == 1
    assert "timed out" in captured.err
