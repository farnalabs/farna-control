"""Unit tests for scripts/run_pnpm_audit.py (deploy pnpm-audit classifier).

The old deploy gate retried ``pnpm audit`` a fixed three times and reported
every failure as a transient network error. That conflated three distinct
outcomes, and it retried a deterministic critical advisory (``cross-spawn``
7.0.6) while calling it a network problem. These tests pin the split:

* a clean audit exits 0;
* a critical advisory exits 1 immediately, names the module and the patched
  version, and is never retried;
* a transport failure retries, and a later success exits 0;
* a persistent transport failure honours the attempt cap and exits 2 with a
  distinct registry-outage message;
* any other failure exits 3 with no retry.

The command runner, sleep and clock are injected, so nothing here sleeps for
real or touches the network.
"""

from __future__ import annotations

import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "run_pnpm_audit.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_pnpm_audit.py)")

_loader = SourceFileLoader("run_pnpm_audit", str(_script_path))
_spec = spec_from_loader("run_pnpm_audit", _loader)
mod = module_from_spec(_spec) if _spec is not None else None
if mod is None:
    raise RuntimeError("Could not build a module spec for run_pnpm_audit")
# dataclasses resolve the defining module through sys.modules, so register the
# module before executing it or the @dataclass decorators fail at import.
sys.modules["run_pnpm_audit"] = mod
_loader.exec_module(mod)


def _clean_payload() -> dict:
    return {
        "advisories": {},
        "metadata": {"vulnerabilities": {"critical": 0, "high": 0}},
    }


def _critical_payload() -> dict:
    return {
        "advisories": {
            "1250823": {
                "id": 1250823,
                "module_name": "cross-spawn",
                "severity": "critical",
                "title": "cross-spawn: Command injection on Windows when spawning batch files",
                "vulnerable_versions": ">=7.0.0 <7.1.0",
                "patched_versions": ">=7.1.0",
                "url": "https://github.com/advisories/GHSA-ghv9-86vm-4v8m",
                "findings": [{"version": "7.0.6", "paths": [".>cross-env>cross-spawn"]}],
            }
        },
        "metadata": {"vulnerabilities": {"critical": 1, "high": 0}},
    }


class _Recorder:
    """A fake command runner returning a fixed sequence of attempts."""

    def __init__(self, attempts: list) -> None:
        self._attempts = attempts
        self.calls = 0

    def __call__(self):
        self.calls += 1
        index = min(self.calls - 1, len(self._attempts) - 1)
        return self._attempts[index]


class _SleepRecorder:
    """A fake sleep that records the requested delays instead of sleeping."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def _run(attempts, **kwargs):
    """Drive ``execute`` with a recording runner/sleep and captured output."""
    runner = _Recorder(attempts)
    sleep = _SleepRecorder()
    lines: list[str] = []
    kwargs.setdefault("base_delay", 0.0)
    kwargs.setdefault("budget", 300.0)
    code = mod.execute(
        runner,
        sleep,
        lambda: 0.0,
        output=lines.append,
        **kwargs,
    )
    return code, runner.calls, sleep.delays, "\n".join(lines)


# ---------------------------------------------------------------------------
# parse_audit_json
# ---------------------------------------------------------------------------
def test_parse_audit_json_handles_leading_and_trailing_noise():
    payload = _clean_payload()
    noisy = "pnpm warns loudly first\n" + json.dumps(payload) + "\ntrailing noise"

    parsed = mod.parse_audit_json(noisy)

    assert parsed is not None
    assert parsed["metadata"]["vulnerabilities"]["critical"] == 0


def test_parse_audit_json_returns_none_for_non_json():
    assert mod.parse_audit_json("Error: something exploded") is None


# ---------------------------------------------------------------------------
# Clean audit
# ---------------------------------------------------------------------------
def test_clean_audit_exits_zero_without_retry():
    code, calls, delays, _ = _run([mod.Attempt(0, json.dumps(_clean_payload()))])

    assert code == 0
    assert calls == 1
    assert not delays


# ---------------------------------------------------------------------------
# Critical advisory
# ---------------------------------------------------------------------------
def test_critical_advisory_exits_one_names_module_and_patched_version():
    attempt = mod.Attempt(1, json.dumps(_critical_payload()))

    code, calls, delays, output = _run([attempt])

    assert code == 1
    assert calls == 1
    assert not delays
    assert "cross-spawn" in output
    assert "7.0.6" in output
    assert ">=7.1.0" in output


def test_critical_advisory_does_not_retry_even_when_repeated():
    attempt = mod.Attempt(1, json.dumps(_critical_payload()))

    code, calls, _delays, _ = _run([attempt, attempt, attempt])

    assert code == 1
    assert calls == 1


# ---------------------------------------------------------------------------
# Transport failure then success
# ---------------------------------------------------------------------------
def test_transport_failure_then_success_retries_and_exits_zero():
    attempts = [
        mod.Attempt(1, "", "Error: fetch failed ECONNRESET"),
        mod.Attempt(0, json.dumps(_clean_payload())),
    ]

    code, calls, _delays, _ = _run(attempts)

    assert code == 0
    assert calls == 2


# ---------------------------------------------------------------------------
# Persistent transport failure
# ---------------------------------------------------------------------------
def test_persistent_transport_failure_honours_attempt_cap_and_exits_two():
    failing = mod.Attempt(1, "", "Error: getaddrinfo EAI_AGAIN registry.npmjs.org")

    code, calls, _delays, output = _run([failing], max_attempts=4)

    assert code == 2
    assert calls == 4
    assert "could not reach the npm registry" in output


def test_transport_retry_budget_stops_early():
    failing = mod.Attempt(1, "", "socket hang up")

    code, calls, _delays, output = _run(
        [failing],
        max_attempts=10,
        base_delay=100.0,
        budget=1.0,
    )

    assert code == 2
    assert calls == 1
    assert "retry budget exhausted" in output


def test_http_503_counts_as_transport_failure():
    failing = mod.Attempt(1, "", "HTTP 503 Service Unavailable")

    code, calls, _delays, _ = _run([failing], max_attempts=2)

    assert code == 2
    assert calls == 2


# ---------------------------------------------------------------------------
# Unrecognised failure
# ---------------------------------------------------------------------------
def test_unrecognised_failure_exits_three_without_retry():
    attempt = mod.Attempt(1, "totally unexpected output", "boom")

    code, calls, delays, output = _run([attempt], max_attempts=5)

    assert code == 3
    assert calls == 1
    assert not delays
    assert "unrecognised" in output


# ---------------------------------------------------------------------------
# Pure decision function
# ---------------------------------------------------------------------------
def test_decide_marks_clean_and_critical_actions():
    clean = mod.decide(mod.Attempt(0, json.dumps(_clean_payload())))
    critical = mod.decide(mod.Attempt(1, json.dumps(_critical_payload())))

    assert clean.action == mod.ACTION_CLEAN
    assert critical.action == mod.ACTION_CRITICAL
