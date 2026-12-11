"""Unit tests for scripts/run_sonar_issue_ratchet.py (FAR-3080).

Only the pure comparison and the CLI wiring are exercised: the SonarCloud
fetch is monkeypatched, so no test touches the network.
"""

from __future__ import annotations

import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_sonar_issue_ratchet.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_sonar_issue_ratchet.py)")

_loader = SourceFileLoader("run_sonar_issue_ratchet", str(script_path))
mod = module_from_spec(spec_from_loader("run_sonar_issue_ratchet", _loader))
sys.modules[mod.__name__] = mod
_loader.exec_module(mod)


def _write_baseline(path: Path, **counts: int) -> None:
    path.write_text(json.dumps(counts), encoding="utf-8")


def _fixed_fetch(totals: dict[str, int]):
    def _fetch(_args: object, _token: str) -> dict[str, int]:
        return dict(totals)

    return _fetch


def test_compare_returns_nothing_when_equal_or_below() -> None:
    baseline = {"bug": 1, "vulnerability": 1, "code_smell": 2}
    current = {"bug": 1, "vulnerability": 0, "code_smell": 2}

    assert not mod.compare(current, baseline)


def test_compare_reports_one_violation_per_exceeding_type_with_both_numbers() -> None:
    baseline = {"bug": 0, "vulnerability": 0, "code_smell": 1}
    current = {"bug": 2, "vulnerability": 0, "code_smell": 3}

    violations = mod.compare(current, baseline)

    assert len(violations) == 2
    bug_message = next(v for v in violations if v.startswith("bug"))
    smell_message = next(v for v in violations if v.startswith("code_smell"))
    assert "current unresolved total 2" in bug_message
    assert "baseline 0" in bug_message
    assert "current unresolved total 3" in smell_message
    assert "baseline 1" in smell_message


def test_compare_treats_a_type_absent_from_current_as_zero() -> None:
    baseline = {"bug": 0, "vulnerability": 0, "code_smell": 1}

    assert not mod.compare({"bug": 0}, baseline)


def test_main_exits_zero_when_within_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline_path = tmp_path / "baseline.json"
    _write_baseline(baseline_path, bug=1, vulnerability=0, code_smell=2)
    monkeypatch.setenv("SONAR_TOKEN", "dummy")
    monkeypatch.setattr(mod, "fetch_all", _fixed_fetch({"bug": 1, "vulnerability": 0, "code_smell": 2}))

    exit_code = mod.main(["--baseline", str(baseline_path)])

    assert exit_code == 0
    assert "OK" in capsys.readouterr().out


def test_main_exits_one_when_a_type_exceeds_baseline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline_path = tmp_path / "baseline.json"
    _write_baseline(baseline_path, bug=0, vulnerability=0, code_smell=0)
    monkeypatch.setenv("SONAR_TOKEN", "dummy")
    monkeypatch.setattr(mod, "fetch_all", _fixed_fetch({"bug": 0, "vulnerability": 0, "code_smell": 4}))

    exit_code = mod.main(["--baseline", str(baseline_path)])

    assert exit_code == 1
    err = capsys.readouterr().err
    assert "code_smell" in err
    assert "current unresolved total 4" in err
    assert "baseline 0" in err
    assert "Do NOT raise the baseline" in err


def test_main_fails_closed_when_token_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline_path = tmp_path / "baseline.json"
    _write_baseline(baseline_path, bug=0, vulnerability=0, code_smell=0)
    monkeypatch.delenv("SONAR_TOKEN", raising=False)

    exit_code = mod.main(["--baseline", str(baseline_path)])

    assert exit_code == 2
    assert "SONAR_TOKEN" in capsys.readouterr().err


def test_write_mode_persists_fetched_totals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline_path = tmp_path / "baseline.json"
    monkeypatch.setenv("SONAR_TOKEN", "dummy")
    monkeypatch.setattr(mod, "fetch_all", _fixed_fetch({"bug": 3, "vulnerability": 1, "code_smell": 7}))

    exit_code = mod.main(["--baseline", str(baseline_path), "--write"])

    assert exit_code == 0
    written = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert written == {"bug": 3, "vulnerability": 1, "code_smell": 7}
