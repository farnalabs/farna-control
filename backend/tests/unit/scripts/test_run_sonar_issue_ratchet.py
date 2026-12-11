"""Unit tests for scripts/run_sonar_issue_ratchet.py (FAR-3080).

The SonarCloud HTTP fetch is exercised with a monkeypatched ``urlopen`` (so no
test touches the network) and the dated comparison and CLI wiring are covered.
The committed ``ci.yml`` ratchet step is pinned by a workflow-contract test so
the wiring cannot silently drift from the script's documented contract.
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.error
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Self

import pytest
import yaml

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


# ---------------------------------------------------------------------------
# fetch_total: Basic auth, retry loop, fail-closed non-integer / transport error
# ---------------------------------------------------------------------------
class _FakeResponse:
    """A minimal ``urlopen`` context manager returning a URL-decoded payload."""

    def __init__(self, total: object, status: int = 200) -> None:
        self.status = status
        self._total = total

    def read(self) -> bytes:
        return json.dumps({"total": self._total}).encode("utf-8")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _sequence_urlopen(
    monkeypatch: pytest.MonkeyPatch,
    behaviours: list[object],
) -> list[object]:
    """Patch ``urlopen`` to yield ``behaviours`` in order, recording each request."""
    calls: list[object] = []
    queue = list(behaviours)

    def _fake_urlopen(request: object, timeout: float | None = None) -> object:
        calls.append(request)
        behaviour = queue.pop(0)
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour

    monkeypatch.setattr(mod.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(mod.time, "sleep", lambda _seconds: None)
    return calls


def test_fetch_total_returns_the_total_and_sends_basic_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sequence_urlopen(monkeypatch, [_FakeResponse(7)])

    total = mod.fetch_total(host="https://sonarcloud.io", org="farnalabs", project="p", issue_type="CODE_SMELL", token="tok", retries=2, retry_delay=0)

    assert total == 7
    assert len(calls) == 1
    expected = "Basic " + base64.b64encode(b"tok:").decode()
    assert calls[0].headers["Authorization"] == expected


def test_fetch_total_scopes_the_url_to_a_pull_request_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    scoped = _sequence_urlopen(monkeypatch, [_FakeResponse(0)])
    mod.fetch_total(host="https://sonarcloud.io", org="o", project="p", issue_type="BUG", token="t", pull_request=1234, retries=1, retry_delay=0)
    assert "pullRequest=1234" in scoped[0].full_url

    unscoped = _sequence_urlopen(monkeypatch, [_FakeResponse(0)])
    mod.fetch_total(host="https://sonarcloud.io", org="o", project="p", issue_type="BUG", token="t", retries=1, retry_delay=0)
    assert "pullRequest=" not in unscoped[0].full_url


def test_fetch_total_retries_after_a_non_integer_total_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sequence_urlopen(monkeypatch, [_FakeResponse("7"), _FakeResponse(3)])

    total = mod.fetch_total(host="https://sonarcloud.io", org="o", project="p", issue_type="BUG", token="t", retries=3, retry_delay=0)

    assert total == 3
    assert len(calls) == 2


def test_fetch_total_retries_after_an_http_error_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    error = urllib.error.HTTPError("https://sonarcloud.io", 503, "busy", None, None)
    calls = _sequence_urlopen(monkeypatch, [error, _FakeResponse(1)])

    total = mod.fetch_total(host="https://sonarcloud.io", org="o", project="p", issue_type="BUG", token="t", retries=3, retry_delay=0)

    assert total == 1
    assert len(calls) == 2


def test_fetch_total_raises_after_exhausted_retries_on_a_non_integer_total(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sequence_urlopen(monkeypatch, [_FakeResponse(None), _FakeResponse(None)])

    with pytest.raises(RuntimeError, match="2 attempt"):
        mod.fetch_total(host="https://sonarcloud.io", org="o", project="p", issue_type="BUG", token="t", retries=2, retry_delay=0)

    assert len(calls) == 2


def test_fetch_total_raises_after_exhausted_retries_on_a_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _sequence_urlopen(monkeypatch, [urllib.error.URLError("boom"), urllib.error.URLError("boom"), urllib.error.URLError("boom")])

    with pytest.raises(RuntimeError, match="3 attempt"):
        mod.fetch_total(host="https://sonarcloud.io", org="o", project="p", issue_type="BUG", token="t", retries=3, retry_delay=0)

    assert len(calls) == 3


# ---------------------------------------------------------------------------
# ci.yml workflow contract: the ratchet step is wired + preflight-gated
# ---------------------------------------------------------------------------
def _ci_workflow() -> dict:
    return yaml.safe_load((script_path.parent.parent / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def test_ci_wires_the_ratchet_step_into_the_sonarcloud_job() -> None:
    steps = _ci_workflow()["jobs"]["sonarcloud"]["steps"]
    matching = [step for step in steps if "run_sonar_issue_ratchet.py" in (step.get("run") or "")]

    assert len(matching) == 1, f"expected exactly one ratchet step in the sonarcloud job, found {len(matching)}"
    step = matching[0]
    assert step.get("if") == "steps.preflight.outputs.run == 'true'", "the ratchet step must be skipped wherever the SonarCloud preflight skips (fork / withheld secret)"
    env = step.get("env") or {}
    assert env.get("SONAR_TOKEN") == "${{ secrets.SONAR_TOKEN }}"
    run = step.get("run") or ""
    assert "scripts/run_sonar_issue_ratchet.py" in run
    assert "--pull-request" in run
    assert "PR_NUMBER" in run
