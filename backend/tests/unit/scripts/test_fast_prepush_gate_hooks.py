"""Hook wiring and no-op tests for the fast pre-push gates (FAR-3615..3618).

Proves the four new pre-push hooks are present in .pre-commit-config.yaml with
bounded, changed-files-scoped wiring, that the prepush checklist documents the
test-style command, and that the test-style scanner no-ops when no test files
changed.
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

SCRIPTS_DIR = "scripts"
README_NAME = "README.md"

for _parent in Path(__file__).resolve().parents:
    _quality = _parent / SCRIPTS_DIR / "run_test_suite_quality.py"
    _checklist = _parent / SCRIPTS_DIR / "prepush_checklist.py"
    if _quality.exists() and _checklist.exists():
        break
else:
    raise RuntimeError("Could not find repo scripts")

REPO_ROOT = Path(__file__).resolve().parents[4]
CONFIG = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))

_loader = SourceFileLoader("run_test_suite_quality_for_hook_test", str(_quality))
quality = module_from_spec(spec_from_loader(_loader.name, _loader))
assert quality is not None
sys.modules[_loader.name] = quality
_loader.exec_module(quality)

_cloader = SourceFileLoader("prepush_checklist_for_hook_test", str(_checklist))
checklist = module_from_spec(spec_from_loader(_cloader.name, _cloader))
assert checklist is not None
_cloader.exec_module(checklist)


def _hooks() -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for repo in CONFIG["repos"]:
        found.extend(repo.get("hooks") or [])
    return found


def _hook(hook_id: str) -> dict[str, object]:
    matches = [hook for hook in _hooks() if hook.get("id") == hook_id]
    assert len(matches) == 1
    return matches[0]


def _prepush_ids() -> list[str]:
    return [str(hook.get("id")) for hook in _hooks() if "pre-push" in (hook.get("stages") or [])]


def _assert_prepush_wiring(hook_id: str, script_name: str) -> dict[str, object]:
    hook = _hook(hook_id)
    assert hook.get("stages") == ["pre-push"]
    assert hook.get("language") == "system"
    assert hook.get("pass_filenames") is False
    assert script_name in str(hook.get("entry"))
    assert Path(REPO_ROOT, SCRIPTS_DIR, script_name).is_file()
    return hook


def test_prepush_contract_roundtrip_hook_wiring() -> None:
    hook = _assert_prepush_wiring("prepush-contract-roundtrip-ratchet", "run_check_contract_roundtrip_ratchet.py")
    pattern = re.compile(str(hook["files"]))

    assert pattern.search("backend/src/farna/api/routes/agents.py")
    assert not pattern.search("backend/tests/unit/scripts/test_x.py")


def test_prepush_complexity_hook_wiring() -> None:
    hook = _assert_prepush_wiring("prepush-complexity", "run_check_complexity.py")
    pattern = re.compile(str(hook["files"]))

    assert pattern.search("backend/src/farna/example.py")
    assert pattern.search("frontend/src/views/Example.vue")
    assert pattern.search("frontend/src/lib/example.ts")
    assert not pattern.search(README_NAME)


def test_prepush_sonar_local_rules_hook_wiring() -> None:
    hook = _assert_prepush_wiring("prepush-sonar-local-rules", "run_semgrep_local_rules.py")
    pattern = re.compile(str(hook["files"]))

    assert pattern.search("frontend/src/lib/agentEditorForm.ts")
    assert pattern.search("scripts/run_check_migration_heads.py")
    assert pattern.search(".semgrep/super-linear-regex.yml")
    assert not pattern.search(README_NAME)


def test_prepush_test_style_hook_wiring_and_noop_pattern() -> None:
    hook = _assert_prepush_wiring("prepush-test-style", "run_test_suite_quality.py")
    pattern = re.compile(str(hook["files"]))

    assert pattern.search("backend/tests/unit/scripts/test_x.py")
    assert not pattern.search("backend/src/farna/example.py")
    assert "--changed-files" in str(hook["entry"])


def test_new_prepush_hooks_stay_after_the_checklist_hook() -> None:
    ids = _prepush_ids()
    new_ids = [
        "prepush-contract-roundtrip-ratchet",
        "prepush-complexity",
        "prepush-sonar-local-rules",
        "prepush-test-style",
    ]

    assert ids[0] == "prepush-checklist"
    assert "prepush-mypy" in ids
    for hook_id in new_ids:
        assert hook_id in ids
        assert ids.index(hook_id) > ids.index("prepush-checklist")


def test_prepush_checklist_documents_test_style_command() -> None:
    rendered = checklist.render_checklist({})

    assert "scripts/run_test_suite_quality.py --changed-files origin/main" in rendered


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed git argv against a temp repo; S607 git from PATH in test
        ["git", "-C", str(repo), "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],  # noqa: S607 - git from PATH in a temp test repo
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )


def test_test_style_scanner_noops_when_no_test_files_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / README_NAME).write_text("no tests here\n", encoding="utf-8")
    _git(tmp_path, "add", README_NAME)
    _git(tmp_path, "commit", "-q", "-m", "init")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr(quality, "REPO_ROOT", tmp_path)

    rc = quality.main(["--changed-files"])

    captured = capsys.readouterr()
    assert rc == 0
    assert "No scoped test files changed" in captured.out
