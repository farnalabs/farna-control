"""Unit tests for scripts/run_affected_tests.py selection + suite grouping.

Guards two regressions in the pre-push affected-tests gate:

1. Over-selection by stem: ``backend/src/api/me.py`` must not glob-match
   ``test_metrics_ingest.py`` (bare ``test_{stem}*`` prefix matching used to).
2. Cross-suite process mixing: suites (unit / integration / bdd) must be run
   as SEPARATE pytest processes — ``tests/bdd/conftest.py`` sets
   ``DATABASE_URL``/``FARNA_CONTROL_DB`` at import time, and when a BDD file and an
   integration file ran in one process, the BDD env leaked into the
   integration tests (sqlite engine vs testcontainers Postgres). The runner's
   grouping loop maps each suite to one ``_run_pytest`` call, so the output
   of ``_group_by_suite`` directly determines the process split.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "run_affected_tests.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/run_affected_tests.py)")

_loader = SourceFileLoader("run_affected_tests", str(script_path))
_spec = spec_from_loader("run_affected_tests", _loader)
assert _spec is not None
mod = module_from_spec(_spec)
_loader.exec_module(mod)


def _make_backend_tree(tmp_path: Path) -> None:
    (tmp_path / "backend" / "tests" / "unit" / "api").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "tests" / "integration").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "tests" / "bdd" / "steps").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "src" / "api").mkdir(parents=True, exist_ok=True)


def test_me_stem_matches_genuinely_affected_tests(tmp_path, monkeypatch):
    _make_backend_tree(tmp_path)
    for name in (
        "test_me.py",
        "test_me_password.py",
        "test_me_hitl_email_preferences.py",
        "test_metrics_ingest.py",
    ):
        (tmp_path / "backend" / "tests" / "unit" / "api" / name).touch()
    (tmp_path / "backend" / "src" / "api" / "me.py").touch()

    monkeypatch.chdir(tmp_path)
    selected = mod._select_test_files(["backend/src/api/me.py"])

    assert sorted(Path(p).name for p in selected) == [
        "test_me.py",
        "test_me_hitl_email_preferences.py",
        "test_me_password.py",
    ]


def test_metrics_only_tree_selects_nothing_for_me_change(tmp_path, monkeypatch):
    _make_backend_tree(tmp_path)
    (tmp_path / "backend" / "tests" / "integration" / "test_metrics_ingest.py").touch()
    (tmp_path / "backend" / "src" / "api" / "me.py").touch()

    monkeypatch.chdir(tmp_path)
    selected = mod._select_test_files(["backend/src/api/me.py"])

    assert not selected


def test_changed_test_files_still_selected_directly(tmp_path, monkeypatch):
    _make_backend_tree(tmp_path)
    test_file = "backend/tests/unit/api/test_me_password.py"
    (tmp_path / test_file).touch()

    monkeypatch.chdir(tmp_path)
    selected = mod._select_test_files([test_file])

    assert test_file in selected


def test_scripts_change_selects_the_tests_that_read_that_script(tmp_path, monkeypatch):
    """A ``scripts/*`` text change must run the tests that pin it (FAR-3084).

    ``scripts/`` edits never touch ``backend/``, so the backend-only selector used
    to pick nothing and a stale text pin could pass the PR-tier gate green. The
    selector now maps a changed script to the test modules that reference its
    filename, and leaves unrelated test modules out.
    """
    _make_backend_tree(tmp_path)
    (tmp_path / "scripts" / "macos").mkdir(parents=True)
    (tmp_path / "scripts" / "macos" / "install.sh").write_text("echo hi\n", encoding="utf-8")
    pinning = tmp_path / "backend" / "tests" / "unit" / "test_macos_installer_normalize.py"
    pinning.write_text('installer = REPO_ROOT / "scripts" / "macos" / "install.sh"\n', encoding="utf-8")
    unrelated = tmp_path / "backend" / "tests" / "unit" / "test_unrelated.py"
    unrelated.write_text("pass\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    selected = mod._select_test_files(["scripts/macos/install.sh"])

    assert sorted(Path(p).name for p in selected) == ["test_macos_installer_normalize.py"]


def test_is_collectable_test_matches_pytest_defaults():
    assert mod._is_collectable_test("test_foo.py")
    assert mod._is_collectable_test("foo_test.py")
    assert not mod._is_collectable_test("testcontainers_harness.py")
    assert not mod._is_collectable_test("helpers.py")


def test_helper_module_maps_to_its_stem_tests_and_is_never_run_directly(tmp_path, monkeypatch):
    """A support module under tests/ is not a test module.

    Pytest collects nothing from ``tests/helpers/testcontainers_harness.py`` and
    exits 5, so the selector must run the tests for its stem instead of handing
    the helper itself to pytest (CI ``Test (Backend) affected`` regression).
    """
    _make_backend_tree(tmp_path)
    helper = "backend/tests/helpers/testcontainers_harness.py"
    (tmp_path / "backend" / "tests" / "helpers").mkdir(parents=True, exist_ok=True)
    (tmp_path / helper).touch()
    for name in (
        "test_testcontainers_harness.py",
        "test_testcontainers_harness_pull_retry.py",
        "test_unrelated.py",
    ):
        (tmp_path / "backend" / "tests" / "unit" / name).touch()

    monkeypatch.chdir(tmp_path)
    selected = mod._select_test_files([helper])

    assert helper not in selected
    assert sorted(Path(p).name for p in selected) == [
        "test_testcontainers_harness.py",
        "test_testcontainers_harness_pull_retry.py",
    ]


def test_suite_grouping_separates_bdd_from_integration():
    paths = [
        "backend/tests/bdd/steps/test_email_settings.py",
        "backend/tests/integration/test_metrics_ingest.py",
        "backend/tests/unit/api/test_me_password.py",
    ]

    grouped = mod._group_by_suite(paths)

    assert sorted(grouped) == ["bdd", "integration", "unit"]
    assert grouped["bdd"] == ["backend/tests/bdd/steps/test_email_settings.py"]
    assert grouped["integration"] == ["backend/tests/integration/test_metrics_ingest.py"]
    assert grouped["unit"] == ["backend/tests/unit/api/test_me_password.py"]


def test_suite_grouping_covers_integration_bdd_subdir_as_integration():
    grouped = mod._group_by_suite(["backend/tests/integration/bdd/test_x.py"])

    assert grouped == {"integration": ["backend/tests/integration/bdd/test_x.py"]}


def test_grouping_loop_runs_one_pytest_process_per_suite(monkeypatch):
    """Each suite group maps to exactly one _run_pytest call, mirroring CI timeouts."""
    calls: list[tuple[list[str], int]] = []

    def fake_run(paths, timeout=120):
        calls.append((paths, timeout))
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    test_paths = [
        "backend/tests/bdd/steps/test_email_settings.py",
        "backend/tests/integration/test_metrics_ingest.py",
        "backend/tests/unit/api/test_me_password.py",
    ]
    grouped = mod._group_by_suite(test_paths)
    worst = 0
    for suite, paths in grouped.items():
        code = mod._run_pytest(paths, timeout=mod.SUITE_TIMEOUTS.get(suite, 120))
        if code != 0:
            worst = code

    assert worst == 0
    assert len(calls) == 3
    for paths, _timeout in calls:
        assert len(paths) == 1
    integration_calls = [c for c in calls if c[0][0].startswith("backend/tests/integration")]
    assert integration_calls[0][1] == 300


def test_main_propagates_worst_group_exit_code(monkeypatch):
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/tests/unit/api/x.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: ["backend/tests/unit/api/x.py"])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: {"unit": paths})
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, timeout: 3)

    rc = mod.main(["--base", "origin/main"])

    assert rc == 3


def test_matches_stem_word_boundary():
    assert mod._matches_stem("test_me.py", "me")
    assert mod._matches_stem("test_me_password.py", "me")
    assert not mod._matches_stem("test_metrics_ingest.py", "me")
    assert mod._matches_stem("test_me_2023.py", "me")


# ---------------------------------------------------------------------------
# Pre-push profile (--prepush): bounds, deferrals, guards
# ---------------------------------------------------------------------------
def _make_prepush_tree(tmp_path: Path) -> None:
    """A fake repo tree with one runnable (unit) and one Docker (integration) test."""
    for rel in (
        "backend/tests/unit/api/test_me.py",
        "backend/tests/integration/test_me_db.py",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    (tmp_path / "backend" / "src" / "api").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "src" / "api" / "me.py").touch()


def test_collect_changed_files_returns_none_when_scope_is_unknown(monkeypatch):
    """Unknown scope is distinct from an empty diff (never conflated)."""
    monkeypatch.setattr(mod, "_resolve_merge_base", lambda _ref: None)
    assert mod._collect_changed_files("origin/main") is None


def test_collect_changed_files_returns_empty_list_for_an_empty_diff(monkeypatch):
    """An empty diff is "nothing to do", not "scope unknown"."""

    def fake_git(*args):
        if args[0] == "merge-base":
            return "abc123"
        return ""

    monkeypatch.setattr(mod, "_git", fake_git)
    assert not mod._collect_changed_files("origin/main")


def test_prepush_refuses_when_the_scope_cannot_be_resolved(monkeypatch, capsys):
    """A gate that cannot see the diff must not silently skip nor widen to the full suite."""
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: None)
    monkeypatch.setattr(mod, "_run_pytest", lambda *args, **kwargs: 0)

    assert mod.main(["--prepush"]) == 2

    err = capsys.readouterr().err
    assert "cannot resolve the changed-path scope" in err
    assert "never falls back to the full backend suite" in err


def test_non_prepush_still_skips_quietly_when_the_scope_is_unknown(monkeypatch, capsys):
    """The ad hoc (non pre-push) invocation keeps its historical exit 0."""
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: None)

    assert mod.main([]) == 0

    assert "skipping" in capsys.readouterr().err


def test_prepush_runs_the_unit_suite_and_defers_the_docker_suite(tmp_path, monkeypatch, capsys):
    _make_prepush_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/api/me.py"])
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    run_calls: list[dict] = []

    def fake_run(paths, **kwargs):
        run_calls.append({"paths": paths, **kwargs})
        return 0

    monkeypatch.setattr(mod, "_run_pytest", fake_run)

    assert mod.main(["--prepush"]) == 0

    suites_run = [call["paths"][0].split("/")[0] for call in run_calls]
    assert suites_run == ["tests"]
    integration_paths = [call["paths"] for call in run_calls if call["paths"][0].startswith("tests/integration")]
    assert not integration_paths
    err = capsys.readouterr().err
    assert "deferred to CI: suite [integration]" in err
    assert "needs Docker/testcontainers" in err


def test_prepush_defers_infrastructure_dependent_suites_with_a_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    grouped = {
        "unit": ["backend/tests/unit/test_a.py"],
        "bdd": ["backend/tests/bdd/steps/test_b.py"],
        "e2e": ["backend/tests/e2e/test_c.py"],
        "docker": ["backend/tests/docker/test_d.py"],
        "load": ["backend/tests/load/test_e.py"],
        "conformance": ["backend/tests/conformance/runtime_provider/test_k8s.py"],
        "native": ["backend/tests/native/test_native_runner_matrix.py"],
    }
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/api/me.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: [p for paths in grouped.values() for p in paths])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: grouped)
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: 0)

    assert mod.main(["--prepush"]) == 0

    err = capsys.readouterr().err
    for suite in ("bdd", "e2e", "docker", "load", "conformance", "native"):
        assert f"deferred to CI: suite [{suite}]" in err


def test_default_mode_defers_the_native_suite_with_a_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    grouped = {
        "unit": ["backend/tests/unit/test_a.py"],
        "native": ["backend/tests/native/test_native_runner_matrix.py"],
    }
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/api/me.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: [p for paths in grouped.values() for p in paths])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: grouped)
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    run_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: run_calls.append(paths) or 0)

    assert mod.main([]) == 0

    err = capsys.readouterr().err
    assert "deferred to CI: suite [native]" in err
    assert "native bundle install" in err
    assert run_calls == [["tests/unit/test_a.py"]]


def test_default_mode_native_only_selection_is_deferred_not_failed(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/tests/native/test_native_runner_matrix.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: ["backend/tests/native/test_native_runner_matrix.py"])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: {"native": list(paths)})
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("the native suite must not be handed to pytest without a native bundle install")

    monkeypatch.setattr(mod, "_run_pytest", _must_not_run)

    assert mod.main([]) == 0
    err = capsys.readouterr().err
    assert "deferred to CI: suite [native]" in err


def test_pr_ready_verify_boundaries_defers_the_native_suite():
    pr_ready_path = script_path.parent / "pr_ready.py"
    loader = SourceFileLoader("pr_ready_for_native_boundary", str(pr_ready_path))
    spec = spec_from_loader("pr_ready_for_native_boundary", loader)
    assert spec is not None
    pr_ready = module_from_spec(spec)
    loader.exec_module(pr_ready)
    native_test = "backend/tests/native/test_native_runner_matrix.py"

    runnable, deferred = pr_ready.verify_boundaries([native_test], 40)

    assert not runnable
    assert [entry["file"] for entry in deferred] == [native_test]
    assert "native" in str(deferred[0]["reason"])


def test_prepush_defers_the_live_cluster_conformance_suite_with_a_reason(tmp_path, monkeypatch, capsys):
    """A change to k8s.py maps its live-cluster conformance test; it is deselected
    by the default addopts, so running it without an explicit marker collects zero
    tests and exits 5. The pre-push profile must defer it (the K8s conformance
    workflow runs it) rather than run it and fail the gate for the wrong reason."""
    monkeypatch.chdir(tmp_path)
    grouped = {
        "conformance": ["backend/tests/conformance/runtime_provider/test_k8s_conformance.py"],
        "unit": ["backend/tests/unit/core/runtime_provider/test_k8s.py"],
    }
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/farna/core/runtime_provider/k8s.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: [p for paths in grouped.values() for p in paths])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: grouped)
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    run_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: run_calls.append(paths) or 0)

    assert mod.main(["--prepush"]) == 0

    err = capsys.readouterr().err
    assert "deferred to CI: suite [conformance]" in err
    assert "live Kubernetes cluster" in err
    assert not any(call[0].startswith("tests/conformance") for call in run_calls)
    assert run_calls == [["tests/unit/core/runtime_provider/test_k8s.py"]]


def test_prepush_caps_the_selection_and_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    selected = [f"backend/tests/unit/test_{index}.py" for index in range(10)]
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/api/me.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: list(selected))
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: {"unit": list(paths)})
    monkeypatch.setattr(mod, "_is_whole_suite", lambda value, root=None: False)
    run_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: run_calls.append(paths) or 0)

    assert mod.main(["--prepush", "--max-files", "3"]) == 0

    assert len(run_calls[0]) == 3
    assert "Notice: 10 affected test files" in capsys.readouterr().err


def test_prepush_defers_remaining_suites_when_the_time_budget_is_spent(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    grouped = {
        "unit": ["backend/tests/unit/test_a.py"],
        "connectors": ["backend/tests/connectors/test_b.py"],
    }
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/api/me.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: [p for paths in grouped.values() for p in paths])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: grouped)
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    # A budget of 1s is already spent by the time the first suite starts.
    # Replace the module's clock reference (never the global ``time`` module, so
    # no other machinery in this process is affected).
    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=iter([0.0, 5.0, 5.0]).__next__))
    run_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: run_calls.append(paths) or 0)

    assert mod.main(["--prepush", "--time-budget-seconds", "1"]) == 0

    assert not run_calls
    err = capsys.readouterr().err
    assert "pre-push time budget was exhausted" in err


def test_prepush_refuses_to_run_the_entire_backend_suite(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/api/me.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: ["backend/tests/unit/test_a.py"] * 5)
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: True)
    monkeypatch.setattr(mod, "_run_pytest", lambda *args, **kwargs: 0)

    assert mod.main(["--prepush"]) == 2

    err = capsys.readouterr().err
    assert "entire backend test suite" in err


def test_prepush_prints_the_rerun_command_on_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/tests/unit/test_a.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: ["backend/tests/unit/test_a.py"])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: {"unit": list(paths)})
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: 1)

    assert mod.main(["--prepush"]) == 1

    err = capsys.readouterr().err
    assert "Rerun locally with:" in err
    assert "run_affected_tests.py --base origin/main --prepush" in err


def test_prepush_forwards_the_time_budget_as_a_wall_clock_bound(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/tests/unit/test_a.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: ["backend/tests/unit/test_a.py"])
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: {"unit": list(paths)})
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    captured: list[dict] = []
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: captured.append(kwargs) or 0)

    assert mod.main(["--prepush", "--time-budget-seconds", "60"]) == 0

    assert captured[0]["wall_timeout"] is not None


def test_parse_args_rejects_a_non_positive_max_files(capsys):
    assert mod._parse_args(["--prepush", "--max-files", "0"]) is None
    assert "--max-files expects a positive integer" in capsys.readouterr().err


def test_parse_args_rejects_an_unknown_flag(capsys):
    assert mod._parse_args(["--nope"]) is None
    assert "unexpected argument" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Child environment: a stale shared pytest temp root must not fail the gate
# ---------------------------------------------------------------------------
def test_run_pytest_hands_pytest_an_isolated_temp_root_and_strips_git_context(monkeypatch):
    """A dangling ``pytest-current`` symlink in the shared temp root exits 1 with every test green."""
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")

    assert mod._run_pytest(["tests/unit/x.py"], timeout=60, wall_timeout=30) == 0

    env = captured["env"]
    assert isinstance(env, dict)
    assert "GIT_DIR" not in env
    assert "PYTEST_DEBUG_TEMPROOT" in env
    assert captured["timeout"] == 30
    assert captured["cwd"] == "backend"


def test_run_pytest_removes_the_isolated_temp_root_after_the_suite(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    assert mod._run_pytest(["tests/unit/x.py"]) == 1

    env = captured["env"]
    assert isinstance(env, dict)
    assert not Path(env["PYTEST_DEBUG_TEMPROOT"]).exists()


def test_run_pytest_reports_a_wall_clock_kill_as_a_failure(monkeypatch, capsys):
    def fake_run(cmd, **kwargs):
        raise mod.subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    assert mod._run_pytest(["tests/unit/x.py"], wall_timeout=30) == 1

    assert "wall-clock bound" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# PR-tier targeted integration selection (FAR-3670)
# ---------------------------------------------------------------------------
def test_targeted_integration_gates_are_selected_for_policy_paths(tmp_path, monkeypatch):
    """A policy-surface change selects both ADR 070 gate modules on the PR tier."""
    monkeypatch.chdir(tmp_path)
    expected = [
        "backend/tests/integration/test_rls_policy_gate.py",
        "backend/tests/integration/test_tenant_scope_registry.py",
    ]
    changed_paths = (
        "backend/src/farna/db/migrations/versions/9999_policy_change.py",
        "backend/src/farna/db/tenant_scope.py",
        "backend/src/farna/db/rls.py",
        "backend/tests/integration/test_rls_policy_gate.py",
        "backend/tests/integration/test_tenant_scope_registry.py",
    )

    for changed in changed_paths:
        assert sorted(mod._select_test_files([changed])) == expected, changed


def test_targeted_integration_gates_are_not_selected_for_unrelated_paths(tmp_path, monkeypatch):
    """An unrelated source change must not drag the integration gates into the PR tier."""
    _make_backend_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert not mod._select_test_files(["backend/src/farna/api/me.py"])


def test_prepush_without_the_flag_still_defers_the_targeted_integration_gates(tmp_path, monkeypatch, capsys):
    """The local pre-push profile keeps the integration deferral unchanged."""
    monkeypatch.chdir(tmp_path)
    gates = [
        "backend/tests/integration/test_rls_policy_gate.py",
        "backend/tests/integration/test_tenant_scope_registry.py",
    ]
    run_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/farna/db/tenant_scope.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: list(gates))
    monkeypatch.setattr(mod, "_group_by_suite", lambda paths: {"integration": list(paths)})
    monkeypatch.setattr(mod, "_is_whole_suite", lambda selected, root=None: False)
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: run_calls.append(paths) or 0)

    assert mod.main(["--prepush"]) == 0

    assert not run_calls
    err = capsys.readouterr().err
    assert "deferred to CI: suite [integration]" in err


def test_pr_tier_integration_flag_splits_targeted_gates_from_other_integration_files():
    """With the flag, only the named PR-tier gates bypass the integration deferral."""
    grouped = {
        "integration": [
            "backend/tests/integration/test_other.py",
            "backend/tests/integration/test_rls_policy_gate.py",
            "backend/tests/integration/test_tenant_scope_registry.py",
        ],
        "unit": ["backend/tests/unit/db/test_tenant_scope.py"],
    }

    runnable, deferred = mod._split_deferred(grouped, prepush=True, include_pr_tier_integration=True)

    assert runnable["unit"] == ["backend/tests/unit/db/test_tenant_scope.py"]
    assert runnable["integration"] == [
        "backend/tests/integration/test_rls_policy_gate.py",
        "backend/tests/integration/test_tenant_scope_registry.py",
    ]
    assert len(deferred) == 1
    assert deferred[0][0] == "integration"
    assert deferred[0][2] == ["backend/tests/integration/test_other.py"]


def test_pr_tier_integration_flag_runs_the_gate_files_in_the_integration_suite(tmp_path, monkeypatch, capsys):
    """End to end: the flag runs the selected gates and still reports the deferred remainder."""
    monkeypatch.chdir(tmp_path)
    selected = [
        "backend/tests/integration/test_other.py",
        "backend/tests/integration/test_rls_policy_gate.py",
        "backend/tests/integration/test_tenant_scope_registry.py",
        "backend/tests/unit/db/test_tenant_scope.py",
    ]
    run_calls: list[list[str]] = []
    monkeypatch.setattr(mod, "_collect_changed_files", lambda base: ["backend/src/farna/db/tenant_scope.py"])
    monkeypatch.setattr(mod, "_select_test_files", lambda changed: list(selected))
    monkeypatch.setattr(mod, "_is_whole_suite", lambda value, root=None: False)
    monkeypatch.setattr(mod, "_run_pytest", lambda paths, **kwargs: run_calls.append(paths) or 0)

    assert mod.main(["--prepush", "--include-pr-tier-integration"]) == 0

    assert run_calls == [
        [
            "tests/integration/test_rls_policy_gate.py",
            "tests/integration/test_tenant_scope_registry.py",
        ],
        ["tests/unit/db/test_tenant_scope.py"],
    ]
    err = capsys.readouterr().err
    assert "deferred to CI: suite [integration] (1 file(s))" in err


def test_parse_args_accepts_the_pr_tier_integration_flag():
    options = mod._parse_args(["--prepush", "--include-pr-tier-integration"])

    assert options is not None
    assert options["include_pr_tier_integration"] is True
    assert options["prepush"] is True


def test_rerun_command_keeps_the_pr_tier_integration_flag():
    command = mod._rerun_command("origin/main", True, include_pr_tier_integration=True)

    assert "--prepush --include-pr-tier-integration" in command


def test_ci_pr_tier_affected_tests_job_passes_the_targeted_integration_flag():
    """The PR-tier job must pass the flag, or the selected gates are deferred away."""
    import yaml

    ci_path = script_path.parent.parent / ".github" / "workflows" / "ci.yml"
    workflow = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["backend-affected-tests"]["steps"]
    run_step = next(step for step in steps if "run_affected_tests.py" in str(step.get("run") or ""))

    assert "--prepush" in run_step["run"]
    assert "--include-pr-tier-integration" in run_step["run"]
    assert run_step["env"]["TESTCONTAINERS_RYUK_DISABLED"] == "true"


def test_max_files_cap_never_drops_a_targeted_integration_gate(capsys):
    """A mass change that selects the gates must still run them under the cap."""
    gates = [
        "backend/tests/integration/test_rls_policy_gate.py",
        "backend/tests/integration/test_tenant_scope_registry.py",
    ]
    paths = sorted([f"backend/tests/bdd/test_{index}.py" for index in range(10)] + gates)

    bounded = mod._apply_prepush_bounds(paths, 3)

    assert len(bounded) == 3
    for gate in gates:
        assert gate in bounded
    assert "12 affected test files" in capsys.readouterr().err
