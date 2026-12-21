"""Unit tests for scripts/run_transport_strict.py (FAR-2702).

The strict-transport runner is the CI gate that turns a respx finding into a
non-zero exit. These tests drive its exit-code contract WITHOUT running pytest:
``_run_pytest`` is replaced with a fake that writes (or deliberately does not
write) the report the real instrumentation would produce.

Covered contract:

* a report whose only findings are already baselined exits 0;
* a genuine pytest failure (rc outside ``{0, 5}``) exits 1;
* an unbaselined finding exits 1;
* an unusable base ref exits 2 (fail closed, never a silent no-op);
* selected modules that produce no report exit 2;
* an explicitly requested module that does not exist exits 2;
* ``--write-baseline`` refuses to write when pytest failed (exit 1), refuses an
  explicitly requested module that produced no rows (exit 2), and preserves the
  entries of a baseline-scanned module that produced no rows.
"""

from __future__ import annotations

import json
import os
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

for _parent in Path(__file__).resolve().parents:
    _script = _parent / "scripts" / "run_transport_strict.py"
    if _script.exists():
        break
else:  # pragma: no cover - the script always exists in the repo
    raise RuntimeError("could not find the repo root (scripts/run_transport_strict.py)")

_REPO = _script.parent.parent
_SCRIPT = _script

_spec = spec_from_file_location("run_transport_strict", _SCRIPT)
if _spec is None or _spec.loader is None:  # pragma: no cover - the script always exists
    raise RuntimeError("could not load scripts/run_transport_strict.py")
mod: ModuleType = module_from_spec(_spec)
sys.modules[_spec.name or "run_transport_strict"] = mod
_spec.loader.exec_module(mod)

#: A real, collectable module inside the repo. The fake runner never executes it.
_MODULE = _REPO / "backend" / "tests" / "architecture" / "test_transport_policy.py"


def _write_baseline(path: Path, violations: dict[str, list[dict[str, str]]]) -> None:
    path.write_text(
        json.dumps({"version": 2, "modules": ["tests/architecture/test_transport_policy.py"], "violations": violations}),
        encoding="utf-8",
    )


def _write_report(path: Path, entries: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(entry, sort_keys=True) + "\n" for entry in entries), encoding="utf-8")


def _finding(node: str, detail: str) -> dict[str, str]:
    return {"test": node, "kind": "unused_route", "detail": detail, "fingerprint": mod._fingerprint(detail)}


def test_changed_module_scan_excludes_tier1b_container_suites() -> None:
    """The auto-selection skips the Tier-1b container suites.

    They pull multi-GB images and set a session-scoped ``SSRF_ALLOW_PRIVATE_RANGES``
    opt-in; selecting them into one PR pytest process times them out and leaks the
    env into unit modules that run later in the same process. An explicit path is
    still honoured, so only the automatic changed-module scan is constrained.
    """
    assert mod._is_excluded_changed_module("backend/tests/integration/test_tier1b_models_heavy.py")
    assert mod._is_excluded_changed_module("backend/tests/integration/test_tier1b_connectors_light.py")
    assert not mod._is_excluded_changed_module("backend/tests/unit/core/test_ssrf.py")
    assert not mod._is_excluded_changed_module("backend/tests/integration/test_contract_roundtrip.py")


def test_changed_module_scan_excludes_scim_frontdoor_e2e_suite() -> None:
    """The real-socket Docker SCIM front-door suite is out of scope for the respx ratchet.

    It boots the shipped compose stack and drives real HTTP through the published
    proxy port in its own dedicated CI job, so the strict-mode sentinel must not
    auto-select it into the changed-module pytest process.
    """
    assert mod._is_excluded_changed_module("backend/tests/e2e/scim_frontdoor/test_scim_frontdoor_e2e.py")
    assert not mod._is_excluded_changed_module("backend/tests/e2e/other/test_other_e2e.py")
    assert not mod._is_excluded_changed_module("backend/tests/unit/scripts/test_run_transport_strict.py")


def test_selected_modules_run_integration_last() -> None:
    """Integration modules are ordered last so their session env cannot leak.

    The integration package sets a session-scoped ``DATABASE_URL`` at its
    testcontainer; if a unit module runs after it in the same process, a unit
    ``TestClient`` lazily builds a real asyncpg engine on its private portal
    loop and leaves an unclosed ``Connection._cancel`` that the warning gate
    fails. Ordering integration last keeps that env away from every other
    module (the integration conftest already assumes the neighbours ran first).
    """
    integration = _REPO / "backend" / "tests" / "integration" / "test_contract_roundtrip.py"
    unit = _REPO / "backend" / "tests" / "unit" / "trigger_engine" / "test_trigger_engine.py"
    architecture = _REPO / "backend" / "tests" / "architecture" / "test_transport_policy.py"

    ordered = mod._order_integration_last([integration, unit, architecture])

    assert ordered[-1] == integration
    assert set(ordered) == {integration, unit, architecture}
    assert ordered[:2] == sorted([unit, architecture], key=mod._relative)


def test_baselined_only_report_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = "tests/architecture/test_transport_policy.py::test_sample"
    detail = "GET https://example.test/api/v1/known"
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {node: [{"kind": "unused_route", "fingerprint": mod._fingerprint(detail)}]})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        _write_report(report_path, [_finding(node, detail)])
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), str(_MODULE)])

    assert rc == 0


def test_unbaselined_report_exits_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = "tests/architecture/test_transport_policy.py::test_sample"
    detail = "GET https://example.test/api/v1/new"
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        _write_report(report_path, [_finding(node, detail)])
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), str(_MODULE)])

    assert rc == 1


def test_real_assertion_failure_exits_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        _write_report(report_path, [])
        # 1 is pytest's "a test failed". Baselined findings never fail a test,
        # so this can only be a genuine failure and must not be swallowed.
        return 1

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), str(_MODULE)])

    assert rc == 1


def test_unresolvable_base_ref_exits_two(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    _write_baseline(baseline, {})

    rc = mod.main(["--baseline", str(baseline), "--base-ref", "definitely-not-a-real-revision"])

    assert rc == 2


def test_missing_report_exits_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        # The instrumentation never ran: no main report and no shard.
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), str(_MODULE)])

    assert rc == 2


def test_explicit_missing_module_exits_two(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    _write_baseline(baseline, {})

    rc = mod.main(["--baseline", str(baseline), "backend/tests/does_not_exist.py"])

    assert rc == 2


def test_report_shard_is_read_when_the_main_file_is_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """xdist workers write shards; an empty main file must not hide them."""
    node = "tests/architecture/test_transport_policy.py::test_sample"
    detail = "GET https://example.test/api/v1/known"
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {node: [{"kind": "unused_route", "fingerprint": mod._fingerprint(detail)}]})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("", encoding="utf-8")
        report_path.with_name(f"{report_path.name}.{os.getpid()}.jsonl").write_text(json.dumps(_finding(node, detail)) + "\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    assert mod.main(["--baseline", str(baseline), "--report", str(report), str(_MODULE)]) == 0


# ---------------------------------------------------------------------------
# --write-baseline must never record a run it cannot trust
# ---------------------------------------------------------------------------
def _written_violations(path: Path) -> dict[str, list[dict[str, str]]]:
    return json.loads(path.read_text(encoding="utf-8"))["violations"]


def test_write_baseline_runs_pytest_in_record_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Baseline generation must not fail on the findings it is recording.

    Pointing the hooks at the (stale) baseline and also demanding rc 0 would be
    a deadlock: the run fails on exactly the findings it is meant to record, and
    the runner refuses to write a failed run. Record mode keeps the rc meaningful
    (real test failures only).
    """
    seen: dict[str, bool] = {}
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        seen["record"] = record
        _write_report(report_path, [_finding("tests/architecture/test_transport_policy.py::test_sample", "GET https://example.test/api/v1/x")])
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    assert mod.main(["--baseline", str(baseline), "--report", str(report), "--write-baseline", str(_MODULE)]) == 0
    assert seen["record"] is True


def test_a_plain_run_is_not_in_record_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ratchet itself must fail on new findings, so record mode is opt-in."""
    seen: dict[str, bool] = {}
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {})

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        seen["record"] = record
        _write_report(report_path, [])
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    assert mod.main(["--baseline", str(baseline), "--report", str(report), str(_MODULE)]) == 0
    assert seen["record"] is False


def test_write_baseline_refuses_when_pytest_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed pytest run must not be pinned as the new baseline (rc 1)."""
    node = "tests/architecture/test_transport_policy.py::test_sample"
    detail = "GET https://example.test/api/v1/x"
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {})
    before = baseline.read_text(encoding="utf-8")

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        _write_report(report_path, [_finding(node, detail)])
        return 1  # a real test failure

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), "--write-baseline", str(_MODULE)])

    assert rc == 1
    assert baseline.read_text(encoding="utf-8") == before


def test_write_baseline_refuses_an_explicit_module_with_no_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicitly requested module that reported nothing is not "clean" (rc 2).

    Replacing a scanned module's entries with an empty set silently deletes
    them, and a module that produced no rows is indistinguishable from one that
    was skipped wholesale (missing marker / env, bad selector).
    """
    node = "tests/architecture/test_transport_policy.py::test_sample"
    detail = "GET https://example.test/api/v1/x"
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    _write_baseline(baseline, {node: [{"kind": "unused_route", "fingerprint": mod._fingerprint(detail)}]})
    before = baseline.read_text(encoding="utf-8")

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        _write_report(report_path, [])  # the module produced nothing
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), "--write-baseline", str(_MODULE)])

    assert rc == 2
    assert baseline.read_text(encoding="utf-8") == before


def test_write_baseline_preserves_entries_for_a_scanned_module_with_no_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A baseline-scanned module with no rows keeps its entries (no silent delete).

    The scanned module that DID produce rows is replaced (that is how a fixed
    finding leaves the baseline); the one that produced nothing keeps its
    pre-existing entries, which only --shrink-baseline may drop.
    """
    scanned = "tests/architecture/test_transport_policy.py"
    quiet = "tests/unit/connector_hub/test_n8n_connector.py"
    assert (mod.BACKEND / quiet).exists(), "the preservation fixture must name a real respx module"
    scanned_node = f"{scanned}::test_sample"
    quiet_node = f"{quiet}::test_write_workflow"
    scanned_detail = "GET https://example.test/api/v1/old"
    quiet_detail = "POST https://n8n.example.test/api/v1/workflows"
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.jsonl"
    baseline.write_text(
        json.dumps(
            {
                "version": 2,
                "modules": [scanned, quiet],
                "violations": {
                    scanned_node: [{"kind": "unused_route", "fingerprint": mod._fingerprint(scanned_detail)}],
                    quiet_node: [{"kind": "missing_write_headers", "fingerprint": mod._fingerprint(quiet_detail)}],
                },
            },
        ),
        encoding="utf-8",
    )

    new_scanned_detail = "GET https://example.test/api/v1/new"

    def fake_run(modules, report_path, timeout, jobs, baseline_path, *, record=False):
        _write_report(report_path, [_finding(scanned_node, new_scanned_detail)])
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    rc = mod.main(["--baseline", str(baseline), "--report", str(report), "--write-baseline", "--all"])

    assert rc == 0
    violations = _written_violations(baseline)
    assert violations[quiet_node] == [{"kind": "missing_write_headers", "fingerprint": mod._fingerprint(quiet_detail)}]
    assert violations[scanned_node] == [{"kind": "unused_route", "fingerprint": mod._fingerprint(new_scanned_detail)}]


# ---------------------------------------------------------------------------
# Path containment (S8707) and command-argument injection (S8705)
# ---------------------------------------------------------------------------
def test_baseline_path_that_escapes_the_permitted_roots_exits_two(tmp_path: Path) -> None:
    """A ``--baseline`` traversal is refused (fail closed), never read."""
    escaping = tmp_path.joinpath(*([".."] * 40), "etc", "passwd")
    assert mod.main(["--baseline", str(escaping)]) == 2


def test_run_pytest_separates_module_paths_with_a_double_dash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI-supplied module paths are emitted after ``--`` as plain paths."""
    report = tmp_path / "report.jsonl"
    captured: dict[str, list[str]] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        report.write_text("", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mod, "subprocess", SimpleNamespace(run=fake_run))

    mod._run_pytest([_MODULE], report, 30, 1, tmp_path / "baseline.json")

    command = captured["command"]
    separator = command.index("--")
    assert separator < command.index("tests/architecture/test_transport_policy.py")
    assert all(not argument.startswith("-") for argument in command[separator + 1 :])


def test_git_diff_rejects_an_option_like_or_unsafe_base_ref() -> None:
    """A tainted base ref is whitelisted to a plain revision name."""
    with pytest.raises(mod.BaseRefError, match="not a safe revision name"):
        mod._git_diff_changed_modules("-c=http.sslVerify=false")
    with pytest.raises(mod.BaseRefError, match="not a safe revision name"):
        mod._git_diff_changed_modules("HEAD; rm -rf /")
