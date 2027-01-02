"""Unit tests for ``scripts/pr_ready.py``.

The tool must be trustworthy before a PR exists, so every decision is pinned
here without network access: scope handling (empty, dirty, unknown), proof
delegation, migration/locale/testid/workflow checks, shared-state detection and
the bounded serial verifier.  History input is advisory only and is never
allowed to narrow or execute anything.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "pr_ready.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/pr_ready.py)")

_loader = SourceFileLoader("pr_ready", str(_script_path))
_spec = spec_from_loader("pr_ready", _loader)
assert _spec is not None
mod = module_from_spec(_spec)
_loader.exec_module(mod)

_REAL_REPO = Path(mod.__file__).resolve().parent.parent
_OK_SCRIPT = "print('ok')\n"


def _report(tmp_path: Path, base: str = "origin/main") -> mod.Report:
    return mod.Report(base, tmp_path)


def _write(tmp_path: Path, rel: str, text: str) -> None:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(tmp_path: Path, *args: str) -> None:
    git = shutil.which("git") or "git"
    subprocess.run([git, "-C", str(tmp_path), *args], check=True, capture_output=True, text=True, timeout=60)  # noqa: S603


def _init_repo(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "qa@example.test")
    _git(tmp_path, "config", "user.name", "QA")
    _write(tmp_path, "docs/start.md", "start\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "initial")


def _checks(report: mod.Report) -> list[str]:
    return [str(entry["check"]) for entry in report.blockers]


def _check_status(report: mod.Report, name: str) -> str | None:
    for entry in report.checks:
        if entry["name"] == name:
            return str(entry["status"])
    return None


# ---------------------------------------------------------------------------
# Scope: empty, dirty, unknown
# ---------------------------------------------------------------------------


def test_clean_empty_scope_is_ready(tmp_path):
    _init_repo(tmp_path)
    scope = mod.resolve_scope(tmp_path, "HEAD")
    assert scope is not None
    assert not scope.changed
    assert not scope.dirty


def test_dirty_scope_includes_uncommitted_files(tmp_path):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/new.md", "new\n")

    scope = mod.resolve_scope(tmp_path, "HEAD")

    assert scope is not None
    assert scope.changed == ["docs/new.md"]
    assert scope.dirty


def test_modified_tracked_file_is_in_dirty_scope(tmp_path):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/start.md", "changed\n")

    scope = mod.resolve_scope(tmp_path, "HEAD")

    assert scope is not None
    assert scope.changed == ["docs/start.md"]
    assert scope.dirty


def test_status_paths_preserve_leading_spaces_and_skip_rename_source():
    output = " M docs/start.md\0??  leading.py\0R  new path.py\0old path.py\0"

    assert mod._status_paths(output) == ["docs/start.md", " leading.py", "new path.py"]


def test_unknown_scope_is_reported_and_never_guessed(tmp_path):
    _init_repo(tmp_path)
    report, stop = mod.build_report(tmp_path, "no-such-ref", None, None, False, False, 40, 600.0, 120)

    assert stop == 2
    assert report.scope_unknown
    assert _checks(report) == ["scope"]


def test_committed_deletions_are_in_scope(tmp_path):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/old.md", "old\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "add old")
    _git(tmp_path, "rm", "-q", "docs/old.md")
    _git(tmp_path, "commit", "-q", "-m", "remove old")

    scope = mod.resolve_scope(tmp_path, "HEAD~1")

    assert scope is not None
    assert scope.changed == ["docs/old.md"]


def test_dirty_worktree_blocks_unless_allowed(tmp_path):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/new.md", "new\n")

    blocked, _ = mod.build_report(tmp_path, "HEAD", None, None, False, False, 40, 600.0, 120)
    allowed, _ = mod.build_report(tmp_path, "HEAD", None, None, False, True, 40, 600.0, 120)

    assert "scope" in _checks(blocked)
    assert "scope" not in _checks(allowed)


def test_empty_scope_adds_advice_not_blocker(tmp_path):
    _init_repo(tmp_path)

    report, _ = mod.build_report(tmp_path, "HEAD", None, None, False, False, 40, 600.0, 120)

    assert not report.blockers
    assert any(entry["check"] == "scope" for entry in report.advice)


# ---------------------------------------------------------------------------
# Proof delegation and metadata
# ---------------------------------------------------------------------------


def test_product_change_without_pr_body_is_a_blocker(tmp_path):
    report = _report(tmp_path)
    mod.check_proof(tmp_path, ["backend/src/farna/api/routes/x.py"], None, "origin/main", report)

    assert "proof" in _checks(report)


def test_pr_body_delegates_to_the_real_checker(tmp_path, monkeypatch):
    calls: list[tuple[Path, list[str], str, str]] = []

    def fake_checker(repo: Path, changed: list[str], pr_body: str, base: str) -> tuple[int, str]:
        calls.append((repo, changed, pr_body, base))
        return 0, "prove-the-fix: OK"

    monkeypatch.setattr(mod, "run_proof_checker", fake_checker)
    report = _report(tmp_path)

    mod.check_proof(tmp_path, ["backend/src/farna/api/routes/x.py"], "body.md", "origin/main", report)

    assert calls == [(tmp_path, ["backend/src/farna/api/routes/x.py"], "body.md", "origin/main")]
    assert "proof" not in _checks(report)


def test_real_checker_is_invoked_for_a_valid_body(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("Proves: backend/tests/unit/scripts/test_pr_ready.py::test_clean_empty_scope_is_ready\n", encoding="utf-8")

    code, output = mod.run_proof_checker(_REAL_REPO, ["backend/src/farna/fake.py", "backend/tests/unit/scripts/test_pr_ready.py"], str(body), "origin/main")

    assert code == 0
    assert "OK" in output


def test_real_checker_accepts_a_body_path_with_spaces_under_tmp():
    directory = tempfile.mkdtemp(prefix="pr ready body ")
    try:
        body = Path(directory) / "body file.md"
        body.write_text("Proves: backend/tests/unit/scripts/test_pr_ready.py::test_clean_empty_scope_is_ready\n", encoding="utf-8")

        code, output = mod.run_proof_checker(_REAL_REPO, ["backend/src/farna/fake.py", "backend/tests/unit/scripts/test_pr_ready.py"], str(body), "origin/main")
    finally:
        shutil.rmtree(directory, ignore_errors=True)

    assert code == 0
    assert "OK" in output


def test_real_checker_rejects_a_missing_marker(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("No marker here\n", encoding="utf-8")

    code, output = mod.run_proof_checker(_REAL_REPO, ["backend/src/farna/fake.py"], str(body), "origin/main")

    assert code == 1
    assert "FAILED" in output


def test_checker_failure_is_a_blocker(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "run_proof_checker", lambda *args: (1, "prove-the-fix: FAILED"))
    report = _report(tmp_path)

    mod.check_proof(tmp_path, ["frontend/src/views/X.vue"], "body.md", "origin/main", report)

    assert "proof" in _checks(report)


def test_product_change_defers_pr_metadata(tmp_path):
    report = _report(tmp_path)
    mod.check_metadata(report, ["backend/src/farna/api/routes/x.py"], None)

    assert "metadata" in [str(entry["check"]) for entry in report.deferred]


# ---------------------------------------------------------------------------
# Static source checks
# ---------------------------------------------------------------------------


def test_generated_schema_advises_when_api_changes_alone(tmp_path):
    report = _report(tmp_path)
    mod.check_generated_schema(report, ["backend/src/farna/api/routes/runs.py"])

    assert "generated-schema" in [str(entry["check"]) for entry in report.advice]


def test_generated_schema_passes_when_schema_also_changes(tmp_path):
    report = _report(tmp_path)
    mod.check_generated_schema(report, ["backend/src/farna/api/routes/runs.py", mod.SCHEMA_TS])

    assert not report.advice


def test_missing_i18n_key_is_a_blocker(tmp_path):
    _write(tmp_path, mod.LOCALE_FILE, 'export default { "views": { "Foo": { "title": "Title" } } }\n')
    _write(tmp_path, "frontend/src/views/Foo.vue", "{{ $t('views.Foo.title') }} {{ $t('views.Foo.missing') }}\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, ["frontend/src/views/Foo.vue"], report)

    assert "locale" in _checks(report)


def test_locale_keys_that_resolve_are_clean(tmp_path):
    _write(tmp_path, mod.LOCALE_FILE, 'export default { "views": { "Foo": { "title": "Title" } } }\n')
    _write(tmp_path, "frontend/src/views/Foo.vue", "{{ $t('views.Foo.title') }}\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, ["frontend/src/views/Foo.vue"], report)

    assert not report.blockers


def test_missing_locale_file_blocks_changed_frontend_source(tmp_path):
    _write(tmp_path, "frontend/src/views/Foo.vue", "{{ $t('views.Foo.title') }}\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, ["frontend/src/views/Foo.vue"], report)

    assert "locale" in _checks(report)


def test_unknown_i18n_namespace_is_a_blocker(tmp_path):
    _write(tmp_path, mod.LOCALE_FILE, 'export default { "views": { "Foo": { "title": "Title" } } }\n')
    _write(tmp_path, "frontend/src/views/Foo.vue", "{{ $t('unknownns.key') }}\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, ["frontend/src/views/Foo.vue"], report)

    assert "locale" in _checks(report)


def test_method_t_call_is_not_treated_as_i18n(tmp_path):
    _write(tmp_path, mod.LOCALE_FILE, 'export default { "views": { "Foo": { "title": "Title" } } }\n')
    _write(tmp_path, "frontend/src/views/Foo.vue", "{{ this.t('unknownns.key') }}\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, ["frontend/src/views/Foo.vue"], report)

    assert not report.blockers


def test_invalid_locale_syntax_is_a_blocker(tmp_path):
    _write(tmp_path, mod.LOCALE_FILE, "not an object\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, [mod.LOCALE_FILE], report)

    assert "locale" in _checks(report)


def _write_testid_fixture(
    tmp_path: Path,
    views: dict[str, str],
    elements: dict[str, list[str]],
    owned: dict[str, str | tuple[str, ...]],
) -> None:
    _write(tmp_path, mod.OWNED_PAGES_TEST, f"OWNED_PAGES = {owned!r}\n")
    manifest = ["elements:"]
    for route, testids in elements.items():
        manifest.append(f"  {route}:")
        for testid in testids:
            manifest.append(f"    - testid: {testid}")
            manifest.append("      type: element")
    _write(tmp_path, mod.MANIFEST, "\n".join(manifest) + "\n")
    for rel, text in views.items():
        _write(tmp_path, rel, text)


def test_unregistered_static_testid_is_a_blocker(tmp_path):
    view = "frontend/src/views/Foo.vue"
    _write_testid_fixture(tmp_path, {view: '<div data-testid="known-testid"></div><div data-testid="new-testid"></div>\n'}, {"/foo": ["known-testid"]}, {"/foo": view})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert "testids" in _checks(report)


def test_a_longer_testid_does_not_register_its_prefix(tmp_path):
    view = "frontend/src/views/Foo.vue"
    _write_testid_fixture(tmp_path, {view: '<div data-testid="foo"></div>\n'}, {"/foo": ["foo-bar"]}, {"/foo": view})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert "testids" in _checks(report)


def test_registered_static_testid_passes(tmp_path):
    view = "frontend/src/views/Foo.vue"
    _write_testid_fixture(tmp_path, {view: '<div data-testid="new-testid"></div>\n'}, {"/foo": ["new-testid"]}, {"/foo": view})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert not report.blockers


def test_testid_registered_on_another_route_is_a_blocker(tmp_path):
    view = "frontend/src/views/Foo.vue"
    _write_testid_fixture(tmp_path, {view: '<div data-testid="new-testid"></div>\n'}, {"/foo": [], "/other": ["new-testid"]}, {"/foo": view, "/other": "frontend/src/views/Other.vue"})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert "testids" in _checks(report)


def test_bound_literal_testid_is_checked(tmp_path):
    view = "frontend/src/views/Foo.vue"
    _write_testid_fixture(tmp_path, {view: """<div :data-testid="'bound-id'"></div>\n"""}, {"/foo": []}, {"/foo": view})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert "testids" in _checks(report)


def test_row_testid_ternary_is_checked(tmp_path):
    view = "frontend/src/views/Foo.vue"
    source = """<DataTable :row-testid="isOpen ? 'row-open' : 'row-closed'" />\n"""
    _write_testid_fixture(tmp_path, {view: source}, {"/foo": ["row-open"]}, {"/foo": view})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert "testids" in _checks(report)


def test_computed_row_testid_is_not_collected(tmp_path):
    view = "frontend/src/views/Foo.vue"
    source = """<DataTable :row-testid="isOpen ? 'row-open' : dynamic" />\n"""
    _write_testid_fixture(tmp_path, {view: source}, {"/foo": []}, {"/foo": view})
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report)

    assert not report.blockers


def test_owned_component_row_testid_is_route_scoped(tmp_path):
    view = "frontend/src/views/Foo.vue"
    component = "frontend/src/components/Table.vue"
    _write_testid_fixture(
        tmp_path,
        {view: "<div></div>\n", component: """<Table row-testid="missing-row" />\n"""},
        {"/foo": []},
        {"/foo": (view, component)},
    )
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [component], report)

    assert "testids" in _checks(report)


def test_preexisting_unregistered_testid_does_not_block_with_merge_base(tmp_path):
    _init_repo(tmp_path)
    view = "frontend/src/views/Foo.vue"
    _write_testid_fixture(tmp_path, {view: '<div data-testid="old-id"></div>\n'}, {"/foo": []}, {"/foo": view})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "fixture")
    _write(tmp_path, view, '<div data-testid="old-id"></div><!-- touched -->\n')
    report = _report(tmp_path)

    mod.check_testids(tmp_path, [view], report, merge_base="HEAD")

    assert not report.blockers


def test_changed_component_testids_are_deferred(tmp_path):
    report = _report(tmp_path)
    mod.check_testids(tmp_path, ["frontend/src/components/shared/Widget.vue"], report)

    assert "testids" in [str(entry["check"]) for entry in report.deferred]


def _write_migration(tmp_path: Path, name: str, revision: str, down: str | None) -> str:
    rel = f"{mod.MIGRATIONS_PREFIX}{name}"
    down_literal = "None" if down is None else f'"{down}"'
    _write(tmp_path, rel, f'"""migration."""\nrevision: str = "{revision}"\ndown_revision: str | None = {down_literal}\n')
    return rel


def test_valid_migration_chain_passes(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    child = _write_migration(tmp_path, "0002_child.py", "0002", "0001")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert not report.blockers


def test_unannotated_migration_revision_is_known(tmp_path):
    _write(tmp_path, f"{mod.MIGRATIONS_PREFIX}0355_base.py", 'revision = "0355"\ndown_revision = None\n')
    child = f"{mod.MIGRATIONS_PREFIX}0356_child.py"
    _write(tmp_path, child, 'revision = "0356"\ndown_revision = "0355"\n')
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert not report.blockers


def test_second_migration_root_is_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    root = _write_migration(tmp_path, "0002_second_root.py", "0002", None)
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [root], report)

    assert "migration" in _checks(report)


def test_multiline_merge_down_revision_is_accepted(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    _write_migration(tmp_path, "0002_a.py", "0002", "0001")
    _write_migration(tmp_path, "0003_b.py", "0003", "0001")
    merge = f"{mod.MIGRATIONS_PREFIX}0004_merge.py"
    _write(tmp_path, merge, 'revision: str = "0004"\ndown_revision: tuple[str, str] | None = (\n    "0002",\n    "0003",\n)\n')
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [merge], report)

    assert not report.blockers


def test_intentional_fork_plus_merge_is_exempt_from_collision(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    fork_a = _write_migration(tmp_path, "0002_a.py", "0002", "0001")
    fork_b = _write_migration(tmp_path, "0003_b.py", "0003", "0001")
    merge = f"{mod.MIGRATIONS_PREFIX}0004_merge.py"
    _write(tmp_path, merge, 'revision: str = "0004"\ndown_revision: tuple[str, str] | None = (\n    "0002",\n    "0003",\n)\n')
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [fork_a, fork_b, merge], report)

    assert not report.blockers


def test_unmerged_second_child_of_the_same_parent_is_still_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    _write_migration(tmp_path, "0002_a.py", "0002", "0001")
    child = _write_migration(tmp_path, "0003_b.py", "0003", "0001")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert "migration" in _checks(report)


def test_duplicate_migration_revision_is_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    child = _write_migration(tmp_path, "0002_child.py", "0001", "0001")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert "migration" in _checks(report)


def test_duplicate_migration_prefix_is_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    child = _write_migration(tmp_path, "0001_child.py", "0002", "0001")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert "migration" in _checks(report)


def test_missing_down_revision_is_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    child = _write_migration(tmp_path, "0002_child.py", "0002", "0999")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert "migration" in _checks(report)


def _write_workflow(tmp_path: Path, run: str) -> str:
    rel = ".github/workflows/check.yml"
    _write(tmp_path, rel, f"jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: {run}\n")
    return rel


def test_workflow_referencing_an_existing_script_passes(tmp_path):
    _write(tmp_path, "scripts/ok.py", _OK_SCRIPT)
    workflow = _write_workflow(tmp_path, "python scripts/ok.py")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [workflow], report)

    assert not report.blockers


def test_workflow_referencing_a_missing_script_is_a_blocker(tmp_path):
    workflow = _write_workflow(tmp_path, "python scripts/missing.py")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [workflow], report)

    assert "workflow" in _checks(report)


def test_invalid_workflow_yaml_is_a_blocker(tmp_path):
    rel = ".github/workflows/bad.yml"
    _write(tmp_path, rel, "jobs: [unclosed\n")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert "workflow" in _checks(report)


def test_workflow_ignores_longer_script_paths_and_comment_mentions(tmp_path):
    _write(tmp_path, "backend/scripts/real.py", _OK_SCRIPT)
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          python backend/scripts/real.py\n          pytest tests/unit/scripts/test_missing.py\n          # see the merge pipeline comment\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_workflow_resolves_job_and_step_working_directory(tmp_path):
    _write(tmp_path, "backend/scripts/scorer.py", _OK_SCRIPT)
    _write(tmp_path, "scripts/root_tool.py", _OK_SCRIPT)
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n"
        "  scored:\n"
        "    runs-on: ubuntu-latest\n"
        "    defaults:\n"
        "      run:\n"
        "        working-directory: backend\n"
        "    steps:\n"
        "      - run: python scripts/scorer.py\n"
        "  rooted:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - working-directory: backend\n"
        "        run: python ../scripts/root_tool.py\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_workflow_missing_script_under_working_directory_is_a_blocker(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  scored:\n    runs-on: ubuntu-latest\n    defaults:\n      run:\n        working-directory: backend\n    steps:\n      - run: python scripts/missing.py\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert "workflow" in _checks(report)


def test_workflow_job_without_steps_is_a_blocker(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(tmp_path, rel, "jobs:\n  empty:\n    runs-on: ubuntu-latest\n")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert any("has no steps" in blocker["message"] for blocker in report.blockers)


def test_workflow_job_with_empty_steps_is_a_blocker(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(tmp_path, rel, "jobs:\n  empty:\n    runs-on: ubuntu-latest\n    steps: []\n")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert any("has no steps" in blocker["message"] for blocker in report.blockers)


def test_workflow_reusable_workflow_job_without_steps_passes(tmp_path):
    _write(tmp_path, ".github/workflows/other.yml", "jobs:\n  nested:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n")
    rel = ".github/workflows/check.yml"
    _write(tmp_path, rel, "jobs:\n  call:\n    uses: ./.github/workflows/other.yml\n")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_workflow_reusable_workflow_job_referencing_missing_local_workflow_is_a_blocker(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(tmp_path, rel, "jobs:\n  call:\n    uses: ./.github/workflows/missing.yml\n")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert any("missing local action/workflow" in str(blocker["message"]) for blocker in report.blockers)


def test_workflow_uses_reference_without_ref_is_a_blocker(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert any("must be owner/repo@ref" in str(blocker["message"]) for blocker in report.blockers)


def test_workflow_step_with_both_uses_and_run_is_a_blocker(tmp_path):
    _write(tmp_path, ".github/actions/demo/action.yml", "name: Demo\n")
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/demo\n        run: echo nope\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert any("both uses and run" in str(blocker["message"]) for blocker in report.blockers)


def test_workflow_ci_pytest_paths_are_not_mistaken_for_repo_scripts(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          uv run pytest tests/unit/scripts/test_run_check_ticket_id_comments.py -q\n          uv run pytest tests/unit/scripts/test_check_pipeline_heartbeat.py -q\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_workflow_release_backend_relative_script_is_not_a_root_script(tmp_path):
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          uv run --no-project --no-build python backend/scripts/generate-sbom.py --output sbom.json\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_workflow_determination_job_working_directory_resolves_script(tmp_path):
    _write(tmp_path, "backend/scripts/score_determination_fixtures.py", _OK_SCRIPT)
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  score:\n    runs-on: ubuntu-latest\n    defaults:\n      run:\n        working-directory: backend\n    steps:\n      - run: |\n          uv run --no-build --no-sync python scripts/score_determination_fixtures.py\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_workflow_mutation_diff_shell_comments_and_parent_script(tmp_path):
    _write(tmp_path, "scripts/run_diff_mutation.py", _OK_SCRIPT)
    rel = ".github/workflows/check.yml"
    _write(
        tmp_path,
        rel,
        "jobs:\n  check:\n    runs-on: ubuntu-latest\n    defaults:\n      run:\n        working-directory: backend\n"
        "    steps:\n      - run: |\n"
        "          # the merge pipeline treats only success as passing\n"
        "          # scripts/commented_out_missing.py is not a live command\n"
        "          uv run --no-build --no-sync python ../scripts/run_diff_mutation.py --budget-minutes 15\n",
    )
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [rel], report)

    assert not report.blockers


def test_script_candidates_preserve_relative_prefixes_and_extensions():
    line = "python ./scripts/root.py && bash ../scripts/nested.sh && pwsh .github/scripts/check.ps1 && python backend/scripts/longer.py && pytest tests/unit/scripts/test_missing.py"

    assert mod._script_candidates(line, "") == [
        "./scripts/root.py",
        "../scripts/nested.sh",
        ".github/scripts/check.ps1",
    ]


def test_script_candidates_ignore_pathological_non_matching_token():
    line = "python scripts/" + "a." * 4000 + "txt"

    assert not mod._script_candidates(line, "")


def test_workflow_handles_pathological_non_matching_script_like_line(tmp_path):
    _write(tmp_path, "scripts/ok.py", _OK_SCRIPT)
    noisy = "scripts/" + "a." * 2000 + "txt"
    workflow = _write_workflow(tmp_path, f"python {noisy} ./scripts/ok.py")
    report = _report(tmp_path)

    mod.check_workflow_contracts(tmp_path, [workflow], report)

    assert not report.blockers


# ---------------------------------------------------------------------------
# Shared state at the writer
# ---------------------------------------------------------------------------


def test_module_scope_env_write_is_a_blocker(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, 'import os\n\nos.environ["LEAK"] = "1"\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert "shared-state" in _checks(report)


def test_nested_module_level_env_block_is_a_blocker(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, 'import os\n\nif True:\n    os.environ["LEAK"] = "1"\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert "shared-state" in _checks(report)


def test_nested_module_level_chdir_block_is_a_blocker(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, 'import os\n\ntry:\n    os.chdir("/")\nexcept Exception:\n    pass\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert "shared-state" in _checks(report)


def test_changed_conftest_is_scanned_for_shared_state(tmp_path):
    rel = "backend/tests/unit/conftest.py"
    _write(tmp_path, rel, 'import os\n\nos.environ["LEAK"] = "1"\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert "shared-state" in _checks(report)


def test_changed_conftest_is_explicitly_deferred_in_selection(tmp_path):
    rel = "backend/tests/unit/conftest.py"
    _write(tmp_path, rel, "def pytest_configure(config):\n    pass\n")
    report = _report(tmp_path)

    selected = mod.select_static_tests(tmp_path, [rel], report)

    deferred = [entry for entry in report.deferred if entry["check"] == "affected-tests" and rel in str(entry.get("files"))]
    assert not selected
    assert deferred


def test_non_unit_suite_module_env_write_is_advice_not_a_blocker(tmp_path):
    rel = "backend/tests/architecture/test_x.py"
    _write(tmp_path, rel, 'import os\n\nos.environ.setdefault("SECRET_KEY", "x")\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert not report.blockers
    assert any(entry["check"] == "shared-state" for entry in report.advice)


def test_try_without_finally_does_not_hide_an_env_write(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, 'import os\n\ndef test_x():\n    try:\n        os.environ["A"] = "1"\n    except Exception:\n        pass\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert any(entry["check"] == "shared-state" for entry in report.advice)


def test_function_scope_env_write_is_advice_with_cleanup(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, 'import os\n\ndef test_x():\n    os.environ["LEAK"] = "1"\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert not report.blockers
    advice = [entry for entry in report.advice if entry["check"] == "shared-state"]
    assert advice
    assert "monkeypatch" in str(advice[0]["suggestion"])


def test_env_write_inside_try_finally_is_clean(tmp_path):
    rel = "backend/tests/unit/test_clean.py"
    _write(tmp_path, rel, 'import os\n\ndef test_x():\n    try:\n        os.environ["A"] = "1"\n    finally:\n        os.environ.pop("A", None)\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert not report.blockers
    assert not [entry for entry in report.advice if entry["check"] == "shared-state"]


def test_env_write_only_in_finally_is_advice(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, 'import os\n\ndef test_x():\n    try:\n        pass\n    finally:\n        os.environ["LEAK"] = "1"\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert not report.blockers
    assert any(entry["check"] == "shared-state" for entry in report.advice)


def test_module_scope_chdir_is_a_blocker(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, "import os\n\nos.chdir('/')\n")
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert "shared-state" in _checks(report)


def test_sys_path_mutation_is_advice(tmp_path):
    rel = "backend/tests/unit/test_leak.py"
    _write(tmp_path, rel, "import sys\n\nsys.path.insert(0, 'x')\n")
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    assert not report.blockers
    assert any(entry["check"] == "shared-state" for entry in report.advice)


def test_feature_flag_override_is_deferred_to_the_shared_fix(tmp_path):
    rel = "backend/tests/unit/test_flags.py"
    _write(tmp_path, rel, 'from farna.core.feature_flags import FeatureFlagRegistry\n\nFeatureFlagRegistry._overrides["x"] = True\n')
    report = _report(tmp_path)

    mod.scan_shared_state(tmp_path, [rel], report)

    deferred = [entry for entry in report.deferred if entry["check"] == "shared-state"]
    assert deferred
    assert "4362" in str(deferred[0]["suggestion"])


# ---------------------------------------------------------------------------
# History: advisory only, validated, never narrowing or executing
# ---------------------------------------------------------------------------


def _history_file(tmp_path: Path, payload: object) -> str:
    path = tmp_path / "history.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_history_recommends_a_test_for_a_changed_file(tmp_path):
    _write(tmp_path, "backend/tests/unit/test_widget.py", "def test_x():\n    assert True\n")
    path = _history_file(tmp_path, {"associations": [{"file": "backend/src/farna/widget.py", "test": "backend/tests/unit/test_widget.py", "count": 4, "confidence": "confirmed"}]})
    report = _report(tmp_path)
    associations = mod.load_history(path, tmp_path)

    recommendations = mod.history_recommendations(associations, ["backend/src/farna/widget.py"], report)

    assert recommendations
    assert recommendations[0]["test"] == "backend/tests/unit/test_widget.py"
    assert not report.selected_tests


def test_history_accepts_frontend_tsx_and_jsx_tests(tmp_path):
    _write(tmp_path, "frontend/src/__tests__/Widget.spec.tsx", "export {}\n")
    _write(tmp_path, "frontend/tests/widget.test.jsx", "export {}\n")
    payload = {
        "associations": [
            {"file": "frontend/src/widget.ts", "test": "frontend/src/__tests__/Widget.spec.tsx", "count": 3, "confidence": "confirmed"},
            {"file": "frontend/src/widget.ts", "test": "frontend/tests/widget.test.jsx", "count": 2, "confidence": "cooccurrence"},
        ]
    }
    path = _history_file(tmp_path, payload)
    report = _report(tmp_path)

    associations = mod.load_history(path, tmp_path)
    recommendations = mod.history_recommendations(associations, ["frontend/src/widget.ts"], report)

    assert len(recommendations) == 2
    assert {str(entry["test"]) for entry in recommendations} == {"frontend/src/__tests__/Widget.spec.tsx", "frontend/tests/widget.test.jsx"}


def test_history_does_not_narrow_the_static_selection(tmp_path):
    report = _report(tmp_path)
    selected = mod.select_static_tests(tmp_path, [], report)

    assert not selected
    assert not report.selected_tests


def test_history_rejects_traversal(tmp_path):
    path = _history_file(tmp_path, {"associations": [{"file": "../secret.py", "test": "backend/tests/unit/test_x.py", "count": 1, "confidence": "confirmed"}]})

    with pytest.raises(ValueError, match="unsafe path"):
        mod.load_history(path, tmp_path)


def test_history_rejects_a_non_string_confidence(tmp_path):
    path = _history_file(tmp_path, {"associations": [{"file": "backend/src/farna/x.py", "test": "backend/tests/unit/test_x.py", "count": 1, "confidence": ["confirmed"]}]})

    with pytest.raises(ValueError, match="confidence"):
        mod.load_history(path, tmp_path)


def test_history_rejects_test_traversal(tmp_path):
    path = _history_file(tmp_path, {"associations": [{"file": "backend/src/farna/x.py", "test": "backend/tests/../conftest.py", "count": 1, "confidence": "confirmed"}]})

    with pytest.raises(ValueError, match="unsafe path"):
        mod.load_history(path, tmp_path)


def test_history_rejects_a_non_test_root(tmp_path):
    path = _history_file(tmp_path, {"associations": [{"file": "backend/src/farna/x.py", "test": "backend/src/farna/x.py", "count": 1, "confidence": "occurrence"}]})

    with pytest.raises(ValueError, match="not under a test root"):
        mod.load_history(path, tmp_path)


def test_history_skips_a_missing_test_file(tmp_path):
    path = _history_file(tmp_path, {"associations": [{"file": "backend/src/farna/x.py", "test": "backend/tests/unit/test_missing.py", "count": 1, "confidence": "cooccurrence"}]})

    associations = mod.load_history(path, tmp_path)

    assert not associations


# ---------------------------------------------------------------------------
# Verify: whole files, serial, bounded, explicit deferrals
# ---------------------------------------------------------------------------


def test_verify_boundaries_defers_suites_and_frontend():
    runnable, deferred = mod.verify_boundaries(
        [
            "backend/tests/unit/scripts/test_a.py",
            "backend/tests/integration/test_b.py",
            "frontend/src/__tests__/c.spec.ts",
        ],
        40,
    )

    assert runnable == ["backend/tests/unit/scripts/test_a.py"]
    assert {str(entry["file"]) for entry in deferred} == {"backend/tests/integration/test_b.py", "frontend/src/__tests__/c.spec.ts"}


def test_verify_boundaries_caps_the_file_count():
    paths = [f"backend/tests/unit/scripts/test_{index}.py" for index in range(5)]

    runnable, deferred = mod.verify_boundaries(paths, 2)

    assert runnable == paths[:2]
    assert len(deferred) == 3


def test_verify_runs_serially_and_records_exit_codes(tmp_path, monkeypatch):
    executed: list[str] = []

    def fake_run(_repo: Path, rel: str, _per_test: int, _wall: int) -> tuple[int, str]:
        executed.append(rel)
        return (0, "ok") if rel.endswith("test_a.py") else (1, "failed")

    monkeypatch.setattr(mod, "_run_verify_file", fake_run)
    report = _report(tmp_path)

    mod.run_verify(tmp_path, ["backend/tests/unit/scripts/test_a.py", "backend/tests/unit/scripts/test_b.py"], 40, 600.0, 120, report)

    assert executed == ["backend/tests/unit/scripts/test_a.py", "backend/tests/unit/scripts/test_b.py"]
    assert report.verify["requested"]
    assert "verify" in _checks(report)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_selection_reuses_affected_discovery_on_this_repo():
    report = _report(_REAL_REPO)

    selected = mod.select_static_tests(_REAL_REPO, ["scripts/pr_ready.py"], report)

    assert "backend/tests/unit/scripts/test_pr_ready.py" in selected


def test_changed_frontend_vitest_spec_is_selected(tmp_path):
    spec = "frontend/src/__tests__/FooView.spec.ts"
    _write(tmp_path, spec, "import { describe, it } from 'vitest'\n")
    report = _report(tmp_path)

    selected = mod.select_static_tests(tmp_path, [spec], report)

    assert selected == [spec]


def test_changed_frontend_e2e_spec_is_selected_and_deferred(tmp_path):
    spec = "frontend/tests/e2e/foo.spec.ts"
    _write(tmp_path, spec, "import { test } from '@playwright/test'\n")
    report = _report(tmp_path)

    selected = mod.select_static_tests(tmp_path, [spec], report)
    runnable, deferred = mod.verify_boundaries(selected, 40)

    assert selected == [spec]
    assert not runnable
    reasons = {str(entry["file"]): str(entry["reason"]) for entry in deferred}
    assert "e2e" in reasons[spec]


def test_frontend_source_maps_to_stem_related_vitest_specs(tmp_path):
    source = "frontend/src/views/FooView.vue"
    exact = "frontend/src/__tests__/FooView.spec.ts"
    branch = "frontend/src/__tests__/FooView-branches.spec.ts"
    unrelated = "frontend/src/__tests__/BarView.spec.ts"
    _write(tmp_path, source, "process.stdout.write('FooView')\n")
    _write(tmp_path, exact, "import { describe, it } from 'vitest'\n")
    _write(tmp_path, branch, "import { describe, it } from 'vitest'\n")
    _write(tmp_path, unrelated, "import { describe, it } from 'vitest'\n")
    report = _report(tmp_path)

    selected = mod.select_static_tests(tmp_path, [source], report)

    assert exact in selected
    assert branch in selected
    assert unrelated not in selected


def test_frontend_source_maps_to_importing_vitest_spec(tmp_path):
    source = "frontend/src/lib/format.ts"
    relative_spec = "frontend/src/__tests__/format-misc.spec.ts"
    alias_spec = "frontend/src/__tests__/alias-misc.spec.ts"
    _write(tmp_path, source, "export const fmt = (value: string) => value\n")
    _write(tmp_path, relative_spec, "import { fmt } from '../lib/format'\n")
    _write(tmp_path, alias_spec, "import { fmt } from '@/lib/format'\n")
    report = _report(tmp_path)

    selected = mod.select_static_tests(tmp_path, [source], report)

    assert relative_spec in selected
    assert alias_spec in selected


def test_frontend_source_without_mapped_spec_selects_no_frontend_test(tmp_path):
    source = "frontend/src/views/UnmappedView.vue"
    other_spec = "frontend/src/__tests__/OtherView.spec.ts"
    _write(tmp_path, source, "process.stdout.write('UnmappedView')\n")
    _write(tmp_path, other_spec, "import { describe, it } from 'vitest'\n")
    report = _report(tmp_path)

    selected = mod.select_static_tests(tmp_path, [source], report)

    assert not selected


def test_history_does_not_change_a_non_empty_selection():
    report = _report(_REAL_REPO)
    changed = ["scripts/pr_ready.py"]
    before = mod.select_static_tests(_REAL_REPO, changed, report)
    associations = [{"file": "scripts/pr_ready.py", "test": "backend/tests/unit/scripts/test_run_affected_tests.py", "count": 2, "confidence": "confirmed"}]

    recommendations = mod.history_recommendations(associations, changed, report)
    after = mod.select_static_tests(_REAL_REPO, changed, report)

    assert recommendations
    assert before == after


def test_verify_timeout_is_deferred_not_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_run_verify_file", lambda *args: (124, "exceeded wall bound"))
    report = _report(tmp_path)

    mod.run_verify(tmp_path, ["backend/tests/unit/scripts/test_a.py"], 40, 600.0, 120, report)

    assert not report.blockers
    assert report.verify["deferred"]


def test_verify_command_runs_the_whole_file_with_both_bounds(tmp_path, monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(command, *, cwd, env, timeout):
        captured["command"] = command
        captured["cwd"] = cwd
        captured["env"] = env
        captured["timeout"] = timeout
        return 0, "ok", ""

    monkeypatch.setattr(mod, "_run_process_group", fake_run)

    code, _tail = mod._run_verify_file(tmp_path, "backend/tests/unit/scripts/test_x.py", 90, 300)

    command = captured["command"]
    assert code == 0
    assert "tests/unit/scripts/test_x.py" in command
    assert "-k" not in command
    assert "--timeout=90" in command
    assert "--" in command
    assert command.index("--") < command.index("tests/unit/scripts/test_x.py")
    assert captured["timeout"] == 300


def test_verify_does_not_delete_an_inherited_pytest_temp_root(tmp_path, monkeypatch):
    inherited = tmp_path / "pytest-root"
    inherited.mkdir()
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(inherited))
    monkeypatch.setattr(mod, "_run_process_group", lambda *args, **kwargs: (0, "ok", ""))

    code, _tail = mod._run_verify_file(tmp_path, "backend/tests/unit/scripts/test_x.py", 90, 300)

    assert code == 0
    assert inherited.is_dir()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            fields = stat_path.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
            return fields[0] != "Z"
        except (OSError, IndexError):
            return True
    return True


@pytest.mark.skipif(os.name == "nt", reason="POSIX fake-uv shebang; process-group killpg semantics")
def test_verify_file_timeout_kills_the_whole_child_process_group(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "pids.json"
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as handle:\n"
        "    json.dump({'child': os.getpid(), 'grandchild': grandchild.pid}, handle)\n"
        "    handle.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    code, tail = mod._run_verify_file(repo, "backend/tests/unit/scripts/test_x.py", 90, 3)
    pids = json.loads(pid_file.read_text(encoding="utf-8"))
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (_pid_alive(pids["child"]) or _pid_alive(pids["grandchild"])):
            time.sleep(0.05)
        assert code == 124
        assert "wall bound" in tail
        assert not _pid_alive(pids["child"])
        assert not _pid_alive(pids["grandchild"])
    finally:
        for pid in pids.values():
            if _pid_alive(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, 9)


def test_verify_zero_runnable_preserves_individual_deferral_reasons(tmp_path):
    report = _report(tmp_path)

    mod.run_verify(tmp_path, ["backend/tests/integration/test_b.py", "frontend/src/__tests__/c.spec.ts"], 40, 600.0, 120, report)

    reasons = {str(entry["file"]): str(entry["reason"]) for entry in report.verify["deferred"]}
    assert "needs Docker/testcontainers" in reasons["backend/tests/integration/test_b.py"]
    assert "frontend" in reasons["frontend/src/__tests__/c.spec.ts"]
    assert len(report.verify["deferred"]) == 2


def test_verify_with_no_selection_runs_nothing(tmp_path, monkeypatch):
    executed: list[str] = []
    monkeypatch.setattr(mod, "_run_verify_file", lambda *args: executed.append("ran"))
    report = _report(tmp_path)

    mod.run_verify(tmp_path, [], 40, 600.0, 120, report)

    assert not executed
    assert report.verify["deferred"]


def _mixed_change_files(tmp_path: Path, frontend_files: dict[str, str]) -> None:
    _init_repo(tmp_path)
    _write(tmp_path, "backend/src/farna/widget.py", "VALUE = 1\n")
    _write(tmp_path, "backend/tests/unit/scripts/test_widget.py", "def test_widget():\n    assert True\n")
    for rel, text in frontend_files.items():
        _write(tmp_path, rel, text)


def test_mixed_change_with_unmapped_frontend_does_not_report_verify_pass(tmp_path, monkeypatch):
    _mixed_change_files(tmp_path, {"frontend/src/views/NewView.vue": "process.stdout.write('NewView')\n"})
    monkeypatch.setattr(mod, "_run_verify_file", lambda *args: (0, "ok"))

    report, stop = mod.build_report(tmp_path, "HEAD", None, None, True, True, 40, 600.0, 120)

    assert stop is None
    affected_deferred = [entry for entry in report.deferred if entry["check"] == "affected-tests"]
    assert any("frontend" in str(entry["message"]) for entry in affected_deferred)
    assert report.verify["ran"]
    assert all(entry["exit"] == 0 for entry in report.verify["ran"])
    assert any("frontend" in str(entry["reason"]) for entry in report.verify["deferred"])
    assert _check_status(report, "verify") == "deferred"


def test_mixed_change_defers_selected_frontend_spec_in_verify(tmp_path, monkeypatch):
    _mixed_change_files(
        tmp_path,
        {
            "frontend/src/views/FooView.vue": "process.stdout.write('FooView')\n",
            "frontend/src/__tests__/FooView.spec.ts": "import { describe, it } from 'vitest'\n",
        },
    )
    monkeypatch.setattr(mod, "_run_verify_file", lambda *args: (0, "ok"))

    report, stop = mod.build_report(tmp_path, "HEAD", None, None, True, True, 40, 600.0, 120)

    assert stop is None
    assert "frontend/src/__tests__/FooView.spec.ts" in report.selected_tests
    deferred_files = {str(entry["file"]) for entry in report.verify["deferred"]}
    assert "frontend/src/__tests__/FooView.spec.ts" in deferred_files
    ran_files = {str(entry["file"]) for entry in report.verify["ran"]}
    assert "backend/tests/unit/scripts/test_widget.py" in ran_files
    assert _check_status(report, "verify") == "deferred"


def test_unmapped_backend_change_is_deferred_even_when_frontend_test_is_selected(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    _write(tmp_path, "backend/src/farna/unmapped.py", "VALUE = 1\n")
    _write(tmp_path, "frontend/src/views/FooView.vue", "process.stdout.write('FooView')\n")
    _write(tmp_path, "frontend/src/__tests__/FooView.spec.ts", "import { describe, it } from 'vitest'\n")
    monkeypatch.setattr(mod, "_run_verify_file", lambda *args: (0, "ok"))

    report, stop = mod.build_report(tmp_path, "HEAD", None, None, True, True, 40, 600.0, 120)

    assert stop is None
    assert "frontend/src/__tests__/FooView.spec.ts" in report.selected_tests
    backend_deferred = [entry for entry in report.deferred if entry["check"] == "affected-tests" and "backend" in str(entry["message"])]
    assert backend_deferred
    assert _check_status(report, "verify") == "deferred"


def test_static_default_selects_frontend_specs_without_running_verify(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    _write(tmp_path, "frontend/src/views/FooView.vue", "process.stdout.write('FooView')\n")
    _write(tmp_path, "frontend/src/__tests__/FooView.spec.ts", "import { describe, it } from 'vitest'\n")

    def fail_verify(*args):
        raise AssertionError("verify must not run in static mode")

    monkeypatch.setattr(mod, "_run_verify_file", fail_verify)

    report, stop = mod.build_report(tmp_path, "HEAD", None, None, False, True, 40, 600.0, 120)

    assert stop is None
    assert "frontend/src/__tests__/FooView.spec.ts" in report.selected_tests
    assert not report.verify["requested"]
    assert not report.verify["ran"]


def test_locale_dynamic_concatenation_is_not_a_blocker(tmp_path):
    _write(tmp_path, mod.LOCALE_FILE, 'export default { "views": { "Foo": { "title": "Title" } } }\n')
    _write(tmp_path, "frontend/src/views/Foo.vue", "{{ $t('views.Foo.' + name) }} {{ t('unrelated') }}\n")
    report = _report(tmp_path)

    mod.check_locales(tmp_path, ["frontend/src/views/Foo.vue"], report)

    assert not report.blockers


def test_cli_json_empty_repo_is_ready(tmp_path, capsys):
    _init_repo(tmp_path)

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--json"])

    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert output["status"] == "ready"
    assert not output["changed_files"]


def test_cli_json_dirty_repo_is_blocked(tmp_path, capsys):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/new.md", "new\n")

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--json"])

    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert output["dirty"]
    assert output["blockers"]


def test_cli_unknown_base_exits_two(tmp_path, capsys):
    _init_repo(tmp_path)

    code = mod.main(["--repo", str(tmp_path), "--base", "missing-ref", "--json"])

    output = json.loads(capsys.readouterr().out)
    assert code == 2
    assert output["status"] == "unknown"


def test_cli_rejects_a_missing_pr_body_file(tmp_path):
    _init_repo(tmp_path)

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--pr-body", str(tmp_path / "missing.md")])

    assert code == 2


def test_cli_rejects_an_unsafe_pr_body_path_before_reading(tmp_path, capsys):
    _init_repo(tmp_path)

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--pr-body", str(tmp_path / ".." / "secret.md")])

    assert code == 2
    assert "traversal segment" in capsys.readouterr().err


def test_history_rejects_a_file_outside_the_allowed_roots(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "history.json"
    outside.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mod, "_allowed_input_roots", lambda repo: (allowed.resolve(),))

    with pytest.raises(ValueError, match="outside the repository and temp directory"):
        mod.load_history(str(outside), tmp_path)


def test_proof_checker_rejects_an_unsafe_base_ref(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("Proves: backend/tests/unit/scripts/test_pr_ready.py::test_clean_empty_scope_is_ready\n", encoding="utf-8")

    code, output = mod.run_proof_checker(_REAL_REPO, [], str(body), "--upload-pack=evil")

    assert code == 2
    assert "safe git revision" in output


def test_verify_file_rejects_an_unsafe_test_path(tmp_path):
    code, tail = mod._run_verify_file(tmp_path, "../evil.py", 90, 300)

    assert code == 2
    assert "invalid verify test path" in tail


# ---------------------------------------------------------------------------
# Static preflight: migration heads/cycles, additive classifier, ratchets,
# architecture contracts, test-style scanner and deferred suites
# ---------------------------------------------------------------------------


def test_migration_multiple_heads_introduced_by_changed_migration_is_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    _write_migration(tmp_path, "0002_a.py", "0002", "0001")
    _write_migration(tmp_path, "0003_b.py", "0003", "0001")
    merge = f"{mod.MIGRATIONS_PREFIX}0004_merge.py"
    _write(tmp_path, merge, 'revision: str = "0004"\ndown_revision: tuple[str, str] | None = (\n    "0002",\n    "0003",\n)\n')
    branch = _write_migration(tmp_path, "0005_branch.py", "0005", "0002")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [branch], report)

    assert any("migration heads" in str(blocker["message"]) for blocker in report.blockers)


def test_migration_cycle_reachable_from_changed_migration_is_a_blocker(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    cycle_a = _write_migration(tmp_path, "0002_a.py", "0002", "0003")
    _write_migration(tmp_path, "0003_b.py", "0003", "0002")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [cycle_a], report)

    assert any("cycle" in str(blocker["message"]) for blocker in report.blockers)


class _FakeViolation:
    def render(self) -> str:
        return "0999_bad.py [0999] alter_column\n  detail: renames a column\n  remedy: keep expansion additive"


class _FakeGate:
    def __init__(self, violations: list[_FakeViolation]) -> None:
        self.violations = violations

    def classify_file(self, _path: Path) -> list[_FakeViolation]:
        return list(self.violations)


def _write_changed_migration_with_upgrade(tmp_path: Path) -> str:
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    rel = f"{mod.MIGRATIONS_PREFIX}0002_change.py"
    _write(
        tmp_path,
        rel,
        'from alembic import op\n\nrevision: str = "0002"\ndown_revision = "0001"\n\n\ndef upgrade() -> None:\n    op.execute("SELECT 1")\n',
    )
    return rel


def test_migration_additive_classifier_blocks_contraction(tmp_path, monkeypatch):
    rel = _write_changed_migration_with_upgrade(tmp_path)
    monkeypatch.setattr(mod, "_migration_gate_dependencies_available", lambda: True)
    monkeypatch.setattr(mod, "_load_migration_gate", lambda _repo: _FakeGate([_FakeViolation()]))
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [rel], report)

    assert any(entry["check"] == "migration-gate" for entry in report.blockers)
    assert any(entry["name"] == "migration-gate" and entry["status"] == "blocker" for entry in report.checks)


def test_migration_additive_classifier_passes_clean_migration(tmp_path, monkeypatch):
    rel = _write_changed_migration_with_upgrade(tmp_path)
    monkeypatch.setattr(mod, "_migration_gate_dependencies_available", lambda: True)
    monkeypatch.setattr(mod, "_load_migration_gate", lambda _repo: _FakeGate([]))
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [rel], report)

    assert not report.blockers
    assert any(entry["name"] == "migration-gate" and entry["status"] == "pass" for entry in report.checks)


def test_migration_additive_classifier_defers_without_backend_dependencies(tmp_path, monkeypatch):
    rel = _write_changed_migration_with_upgrade(tmp_path)
    monkeypatch.setattr(mod, "_migration_gate_dependencies_available", lambda: False)
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [rel], report)

    assert not report.blockers
    assert any(entry["name"] == "migration-gate" and entry["status"] == "deferred" for entry in report.checks)
    assert any(entry["check"] == "migration-gate" and entry.get("reason") for entry in report.deferred)


def test_migration_additive_classifier_defers_when_no_upgrade_function(tmp_path):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    child = _write_migration(tmp_path, "0002_child.py", "0002", "0001")
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [child], report)

    assert not report.blockers
    assert any(entry["name"] == "migration-gate" and entry["status"] == "deferred" for entry in report.checks)


def test_migration_classifier_exception_defers_only_failing_file_and_keeps_blockers(tmp_path, monkeypatch):
    _write_migration(tmp_path, "0001_base.py", "0001", None)
    good = f"{mod.MIGRATIONS_PREFIX}0002_good.py"
    _write(
        tmp_path,
        good,
        'from alembic import op\n\nrevision: str = "0002"\ndown_revision = "0001"\n\n\ndef upgrade() -> None:\n    op.execute("SELECT 1")\n',
    )
    boom = f"{mod.MIGRATIONS_PREFIX}0003_boom.py"
    _write(
        tmp_path,
        boom,
        'from alembic import op\n\nrevision: str = "0003"\ndown_revision = "0002"\n\n\ndef upgrade() -> None:\n    op.execute("SELECT 1")\n',
    )

    class _MixedGate:
        def classify_file(self, path: Path) -> list[_FakeViolation]:
            if path.name == "0003_boom.py":
                raise RuntimeError("classifier exploded")
            return [_FakeViolation()]

    monkeypatch.setattr(mod, "_migration_gate_dependencies_available", lambda: True)
    monkeypatch.setattr(mod, "_load_migration_gate", lambda _repo: _MixedGate())
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [good, boom], report)

    assert any(entry["check"] == "migration-gate" and entry.get("files") == [good] for entry in report.blockers)
    assert any(entry["check"] == "migration-gate" and entry.get("files") == [boom] for entry in report.deferred)
    check = next(entry for entry in report.checks if entry["name"] == "migration-gate")
    assert check["status"] == "blocker"
    assert "1 migration(s) deferred" in check["detail"]


def test_migration_classifier_exception_without_violations_is_deferred(tmp_path, monkeypatch):
    rel = _write_changed_migration_with_upgrade(tmp_path)

    class _RaisingGate:
        def classify_file(self, _path: Path) -> list[_FakeViolation]:
            raise RuntimeError("classifier exploded")

    monkeypatch.setattr(mod, "_migration_gate_dependencies_available", lambda: True)
    monkeypatch.setattr(mod, "_load_migration_gate", lambda _repo: _RaisingGate())
    report = _report(tmp_path)

    mod.check_migration(tmp_path, [rel], report)

    assert not report.blockers
    check = next(entry for entry in report.checks if entry["name"] == "migration-gate")
    assert check["status"] == "deferred"
    assert check.get("reason")


def test_ratchet_guard_passes_against_selected_base(tmp_path):
    _write(
        tmp_path,
        "scripts/run_check_ratchet_baseline.py",
        "import sys\nprint('ratchet-baseline guard: OK - none is loosened', file=sys.stderr)\nsys.exit(0)\n",
    )
    report = _report(tmp_path)

    mod.check_ratchet_baselines(tmp_path, "origin/main", report)

    assert not report.blockers
    assert any(entry["name"] == "ratchet-baselines" and entry["status"] == "pass" for entry in report.checks)


def test_ratchet_guard_blocker_reports_only_actionable_failure_lines(tmp_path):
    _write(
        tmp_path,
        "scripts/run_check_ratchet_baseline.py",
        "import sys\n"
        "print('ratchet-baseline guard: OK - [brand] is not loosened against origin/main.', file=sys.stderr)\n"
        "print('ratchet-baseline guard: 1 ratchet(s) LOOSENED against origin/main (explicit --base):', file=sys.stderr)\n"
        "print('  [brand-consistency] baseline - added entry', file=sys.stderr)\n"
        "print('  ADDED   src/new.py: not in the base baseline', file=sys.stderr)\n"
        "sys.exit(1)\n",
    )
    report = _report(tmp_path)

    mod.check_ratchet_baselines(tmp_path, "origin/main", report)

    assert any(entry["check"] == "ratchet-baselines" for entry in report.blockers)
    message = str(report.blockers[0]["message"])
    assert "LOOSENED against origin/main" in message
    assert "ADDED   src/new.py" in message
    assert "OK - [brand]" not in message


def test_ratchet_guard_missing_script_is_deferred(tmp_path):
    report = _report(tmp_path)

    mod.check_ratchet_baselines(tmp_path, "origin/main", report)

    assert not report.blockers
    assert any(entry["name"] == "ratchet-baselines" and entry["status"] == "deferred" for entry in report.checks)
    assert any(entry["check"] == "ratchet-baselines" and entry.get("reason") for entry in report.deferred)


def test_ratchet_guard_dependency_error_is_deferred_not_a_blocker(tmp_path):
    _write(
        tmp_path,
        "scripts/run_check_ratchet_baseline.py",
        "import sys\nprint('ModuleNotFoundError: No module named tomllib', file=sys.stderr)\nsys.exit(1)\n",
    )
    report = _report(tmp_path)

    mod.check_ratchet_baselines(tmp_path, "origin/main", report)

    assert not report.blockers
    assert any(entry["name"] == "ratchet-baselines" and entry["status"] == "deferred" for entry in report.checks)


def test_build_report_passes_merge_base_to_ratchet_and_test_style(tmp_path, monkeypatch):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/changed.md", "changed\n")
    captured: dict[str, str] = {}
    monkeypatch.setattr(mod, "check_ratchet_baselines", lambda _repo, base, _report: captured.__setitem__("ratchet", base))
    monkeypatch.setattr(mod, "check_test_style", lambda _repo, _changed, base, _report: captured.__setitem__("test-style", base))

    mod.build_report(tmp_path, "HEAD", None, None, False, True, 40, 600.0, 120)

    expected = mod._run_git(tmp_path, "rev-parse", "HEAD")
    assert expected is not None
    assert captured["ratchet"] == expected
    assert captured["test-style"] == expected


def test_architecture_contract_script_runs_for_triggering_change(tmp_path):
    _write(tmp_path, mod.MANIFEST, "routes: {}\nsidebar_groups: {}\n")
    _write(
        tmp_path,
        "scripts/run_validate_nav_config.py",
        "import sys\nprint('run_validate_nav_config: OK', file=sys.stderr)\nsys.exit(0)\n",
    )
    report = _report(tmp_path)

    mod.check_architecture_contracts(tmp_path, [mod.MANIFEST], report)

    assert any(entry["name"] == "nav-config" and entry["status"] == "pass" for entry in report.checks)
    assert any(entry["name"] == "translations" and entry["status"] == "deferred" for entry in report.checks)
    assert any(entry["name"] == "graph-schema" and entry["status"] == "skipped" for entry in report.checks)


def test_architecture_contract_script_failure_is_a_blocker(tmp_path):
    _write(tmp_path, mod.MANIFEST, "routes: {}\nsidebar_groups: {}\n")
    _write(
        tmp_path,
        "scripts/run_validate_nav_config.py",
        "import sys\nprint('run_validate_nav_config: FAILED - broken nav', file=sys.stderr)\nsys.exit(1)\n",
    )
    report = _report(tmp_path)

    mod.check_architecture_contracts(tmp_path, [mod.MANIFEST], report)

    assert any(entry["check"] == "nav-config" for entry in report.blockers)
    assert any(entry["name"] == "nav-config" and entry["status"] == "blocker" for entry in report.checks)


def test_architecture_contract_graph_schema_receives_changed_files(tmp_path):
    _write(tmp_path, "frontend/src/views/Foo.vue", "<template />\n")
    _write(
        tmp_path,
        "scripts/run_validate_graph_schema.py",
        "import sys\nargs = sys.argv[1:]\n"
        "if '--' not in args or 'frontend/src/views/Foo.vue' not in args:\n"
        "    print('bad args: ' + repr(args), file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if 'frontend/src/views/Deleted.vue' in args:\n"
        "    print('deleted path was passed: ' + repr(args), file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print('Graph schema validation passed', file=sys.stderr)\n"
        "sys.exit(0)\n",
    )
    report = _report(tmp_path)

    mod.check_architecture_contracts(tmp_path, ["frontend/src/views/Foo.vue", "frontend/src/views/Deleted.vue"], report)

    assert not report.blockers
    assert any(entry["name"] == "graph-schema" and entry["status"] == "pass" for entry in report.checks)


def test_architecture_contract_graph_schema_skips_deleted_frontend_files(tmp_path):
    _write(
        tmp_path,
        "scripts/run_validate_graph_schema.py",
        "import sys\nprint('deleted-only change should not run the graph-schema script', file=sys.stderr)\nsys.exit(1)\n",
    )
    report = _report(tmp_path)

    mod.check_architecture_contracts(tmp_path, ["frontend/src/views/Deleted.vue"], report)

    assert not report.blockers
    assert any(entry["name"] == "graph-schema" and entry["status"] == "skipped" for entry in report.checks)


def test_architecture_contract_missing_script_is_deferred_with_reason(tmp_path):
    report = _report(tmp_path)

    mod.check_architecture_contracts(tmp_path, [".github/workflows/ci.yml"], report)

    assert not report.blockers
    assert any(entry["name"] == "workflow-ascii" and entry["status"] == "deferred" for entry in report.checks)
    deferred = [entry for entry in report.deferred if entry["check"] == "workflow-ascii"]
    assert deferred
    assert deferred[0].get("reason")


def _install_real_test_style_scanner(tmp_path: Path) -> None:
    target = tmp_path / mod.TEST_STYLE_SCANNER
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_REAL_REPO / mod.TEST_STYLE_SCANNER, target)


def _changed_clean_test_file(tmp_path: Path) -> str:
    _init_repo(tmp_path)
    rel = "backend/tests/unit/test_widget.py"
    _write(tmp_path, rel, "def test_widget(result):\n    assert result is not None\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "add test")
    _write(tmp_path, rel, "def test_widget(result):\n    assert result is not None\n    assert isinstance(result, object)\n")
    return rel


def test_test_style_scanner_runs_for_changed_test_file(tmp_path):
    rel = _changed_clean_test_file(tmp_path)
    _install_real_test_style_scanner(tmp_path)
    report = _report(tmp_path)

    mod.check_test_style(tmp_path, [rel], "HEAD", report)

    assert not report.blockers
    check = next(entry for entry in report.checks if entry["name"] == "test-style")
    assert check["status"] == "pass"
    assert check["detail"] == f"1 changed test file(s) scanned by {len(mod._TEST_STYLE_LENS_NAMES)} AST lens(es)"


def test_test_style_scanner_deletion_only_reports_zero_scanned(tmp_path):
    _init_repo(tmp_path)
    rel = "backend/tests/unit/test_widget.py"
    _write(tmp_path, rel, "def test_widget(result):\n    assert result is not None\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "add test")
    _git(tmp_path, "rm", "-q", rel)
    _git(tmp_path, "commit", "-q", "-m", "delete test")
    report = _report(tmp_path)

    mod.check_test_style(tmp_path, [rel], "HEAD~1", report)

    assert not report.blockers
    check = next(entry for entry in report.checks if entry["name"] == "test-style")
    assert check["status"] == "pass"
    assert check["detail"] == "0 changed test file(s) scanned"


def test_test_style_scanner_does_not_invoke_subprocess_runner(tmp_path, monkeypatch):
    rel = _changed_clean_test_file(tmp_path)
    _install_real_test_style_scanner(tmp_path)

    def fail_runner(*_args, **_kwargs):
        raise AssertionError("static test-style must not spawn a script runner")

    monkeypatch.setattr(mod, "_run_static_command", fail_runner)
    monkeypatch.setattr(mod, "_run_repo_script", fail_runner)
    report = _report(tmp_path)

    mod.check_test_style(tmp_path, [rel], "HEAD", report)

    assert not report.blockers
    check = next(entry for entry in report.checks if entry["name"] == "test-style")
    assert check["status"] == "pass"


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group killpg semantics")
def test_run_static_command_timeout_kills_the_whole_child_process_group(tmp_path):
    script = tmp_path / "spawn.py"
    pid_file = tmp_path / "pids.json"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, time\n"
        "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as handle:\n"
        "    json.dump({'child': os.getpid(), 'grandchild': grandchild.pid}, handle)\n"
        "    handle.flush()\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    code, output = mod._run_static_command(tmp_path, [sys.executable, str(script)], timeout=2)
    pids = json.loads(pid_file.read_text(encoding="utf-8"))
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (_pid_alive(pids["child"]) or _pid_alive(pids["grandchild"])):
            time.sleep(0.05)
        assert code is None
        assert "timed out after 2s" in output
        assert not _pid_alive(pids["child"])
        assert not _pid_alive(pids["grandchild"])
    finally:
        for pid in pids.values():
            if _pid_alive(pid):
                with contextlib.suppress(OSError):
                    os.kill(pid, 9)


def test_test_style_scanner_failure_is_a_blocker(tmp_path):
    rel = _changed_clean_test_file(tmp_path)
    _install_real_test_style_scanner(tmp_path)
    _write(tmp_path, rel, "def test_widget(result):\n    assert result.get() == []\n")
    report = _report(tmp_path)

    mod.check_test_style(tmp_path, [rel], "HEAD", report)

    assert any(entry["check"] == "test-style" for entry in report.blockers)
    assert any(entry["name"] == "test-style" and entry["status"] == "blocker" for entry in report.checks)
    assert "empty-container" in str(report.blockers[0]["message"])


def test_test_style_scanner_dependency_error_is_deferred(tmp_path):
    rel = _changed_clean_test_file(tmp_path)
    report = _report(tmp_path)

    mod.check_test_style(tmp_path, [rel], "HEAD", report)

    assert not report.blockers
    assert any(entry["name"] == "test-style" and entry["status"] == "deferred" for entry in report.checks)


def test_test_style_scanner_defers_untracked_test_files(tmp_path):
    _init_repo(tmp_path)
    rel = "backend/tests/unit/test_new.py"
    _write(tmp_path, rel, "def test_new(result):\n    assert result is not None\n")
    report = _report(tmp_path)

    mod.check_test_style(tmp_path, [rel], "HEAD", report)

    assert not report.blockers
    assert any(entry["name"] == "test-style" and entry["status"] == "deferred" for entry in report.checks)
    assert any(entry["check"] == "test-style" and entry.get("reason") for entry in report.deferred)


def test_checks_and_suite_deferrals_render_in_text_and_json(tmp_path, capsys):
    _init_repo(tmp_path)

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--json"])
    output = json.loads(capsys.readouterr().out)

    assert code == 0
    assert "static_checks" not in output
    names = {entry["name"] for entry in output["checks"]}
    assert "coverage" in names
    assert "slow-suites" in names
    coverage = next(entry for entry in output["checks"] if entry["name"] == "coverage")
    slow = next(entry for entry in output["checks"] if entry["name"] == "slow-suites")
    assert coverage["status"] == "deferred"
    assert slow["status"] == "deferred"
    assert coverage.get("reason")
    assert slow.get("reason")
    deferred_checks = {entry["check"] for entry in output["deferred"]}
    assert "coverage" in deferred_checks
    assert "slow-suites" in deferred_checks

    code_text = mod.main(["--repo", str(tmp_path), "--base", "HEAD"])
    text = capsys.readouterr().out

    assert code_text == 0
    assert "static checks:" in text
    assert "coverage" in text
    assert "slow-suites" in text


def test_architecture_contract_semgrep_rule_shape_runs_for_changed_rule(tmp_path):
    _write(
        tmp_path,
        "scripts/run_validate_semgrep_rules.py",
        "import sys\nprint('checked=1 failed=0')\nsys.exit(0)\n",
    )
    report = _report(tmp_path)

    mod.check_architecture_contracts(tmp_path, [".semgrep/test-rule.yml"], report)

    assert any(entry["name"] == "semgrep-rules" and entry["status"] == "pass" for entry in report.checks)


def test_build_report_exposes_new_checks_in_json(tmp_path, capsys):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/changed.md", "changed\n")

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--allow-dirty", "--json"])
    output = json.loads(capsys.readouterr().out)

    assert code == 0
    names = {entry["name"] for entry in output["checks"]}
    assert "ratchet-baselines" in names
    assert "test-style" in names
    assert "nav-config" in names
    assert "workflow-ascii" in names
    ratchet = next(entry for entry in output["checks"] if entry["name"] == "ratchet-baselines")
    assert ratchet["status"] == "deferred"
    assert ratchet.get("reason")


def _pr_base_checker():
    checker = mod._load_script(_REAL_REPO, mod.PR_BASE_CHECKER, "pr_ready_pr_base_guard")
    assert checker is not None
    return checker


def test_pr_base_main_is_allowed_without_loading_the_checker(tmp_path, monkeypatch):
    def fail_loader(*_args, **_kwargs):
        raise AssertionError("the main base must not query GitHub")

    monkeypatch.setattr(mod, "_load_script", fail_loader)
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "main", None, None, report)

    assert not report.blockers
    assert _check_status(report, mod.CHECK_PR_BASE) == "pass"


def test_pr_base_stacked_on_an_open_pr_head_is_allowed(tmp_path, monkeypatch):
    checker = _pr_base_checker()
    seen: dict[str, str] = {}

    def fake_list(repo: str, base: str) -> list:
        seen["repo"] = repo
        seen["base"] = base
        return [checker.OpenPullRequest(number=5000, head_ref=base, base_ref="main")]

    monkeypatch.setattr(checker, "list_open_pull_requests", fake_list)
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "deliver/far-2-base", None, "farnalabs/farna-control", report)

    assert not report.blockers
    assert seen == {"repo": "farnalabs/farna-control", "base": "deliver/far-2-base"}
    assert _check_status(report, mod.CHECK_PR_BASE) == "pass"
    detail = next(entry["detail"] for entry in report.checks if entry["name"] == mod.CHECK_PR_BASE)
    assert "#5000" in detail


def test_pr_base_synthetic_branch_is_a_blocker(tmp_path, monkeypatch):
    checker = _pr_base_checker()
    monkeypatch.setattr(checker, "list_open_pull_requests", lambda repo, base: [])
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "dist/far-3529-base", "deliver/far-2-child", "farnalabs/farna-control", report)

    assert report.blockers
    assert _checks(report) == [mod.CHECK_PR_BASE]
    assert _check_status(report, mod.CHECK_PR_BASE) == "blocker"
    message = str(report.blockers[0]["message"])
    assert "dist/far-3529-base" in message
    assert "main" in message
    assert "stack" in message
    assert "<number>" not in message


def test_pr_base_lookup_failure_is_a_blocker(tmp_path, monkeypatch):
    checker = _pr_base_checker()

    def broken(repo: str, base: str) -> list:
        raise checker.PrBaseGuardError("`gh pr list` failed (exit 1): HTTP 403")

    monkeypatch.setattr(checker, "list_open_pull_requests", broken)
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "dist/far-3529-base", "", "farnalabs/farna-control", report)

    assert report.blockers
    assert _check_status(report, mod.CHECK_PR_BASE) == "blocker"
    message = str(report.blockers[0]["message"])
    assert "HTTP 403" in message
    assert "could not verify" in message


def test_pr_base_equal_to_head_is_a_blocker(tmp_path, monkeypatch):
    checker = _pr_base_checker()
    monkeypatch.setattr(checker, "list_open_pull_requests", lambda repo, base: [checker.OpenPullRequest(number=11, head_ref=base)])
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "feat/same-branch", "feat/same-branch", "farnalabs/farna-control", report)

    assert report.blockers
    assert "own head branch" in str(report.blockers[0]["message"])


def test_pr_base_non_main_without_a_resolvable_repository_is_a_blocker(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "dist/far-3529-base", "", None, report)

    assert report.blockers
    assert "--pr-repository" in str(report.blockers[0]["message"])


def test_pr_base_invalid_repository_is_a_blocker(tmp_path):
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "dist/far-3529-base", "", "not a repo", report)

    assert report.blockers
    assert "invalid --pr-repository" in str(report.blockers[0]["message"])


def test_pr_base_invalid_branch_is_a_blocker(tmp_path):
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "--evil", None, None, report)

    assert report.blockers
    assert "not a safe git revision" in str(report.blockers[0]["message"])


def test_pr_base_missing_checker_script_is_a_blocker(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_load_script", lambda *_args: None)
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "dist/far-3529-base", "", "farnalabs/farna-control", report)

    assert report.blockers
    assert mod.PR_BASE_CHECKER in str(report.blockers[0]["message"])


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/farnalabs/farna-control.git",
        "https://github.com/farnalabs/farna-control",
        "git@github.com:farnalabs/farna-control.git",
        "ssh://git@github.com/farnalabs/farna-control.git",
    ],
)
def test_pr_base_repository_resolves_from_origin_remote(tmp_path, monkeypatch, remote):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    _init_repo(tmp_path)
    _git(tmp_path, "remote", "add", "origin", remote)

    assert mod._resolve_github_repository(tmp_path, None) == "farnalabs/farna-control"


def test_pr_base_repository_lookup_uses_the_origin_remote_for_the_open_pr_query(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    _init_repo(tmp_path)
    _git(tmp_path, "remote", "add", "origin", "https://github.com/farnalabs/farna-control.git")
    checker = _pr_base_checker()
    seen: list[str] = []

    def fake_list(repo: str, base: str) -> list:
        seen.append(repo)
        return []

    monkeypatch.setattr(checker, "list_open_pull_requests", fake_list)
    report = _report(tmp_path)

    mod.check_pr_base_branch(tmp_path, "dist/far-3529-base", "", None, report)

    assert seen == ["farnalabs/farna-control"]
    assert report.blockers


def test_cli_pr_base_defaults_to_main_and_passes_without_network(tmp_path, monkeypatch, capsys):
    _init_repo(tmp_path)

    def fail_loader(*_args, **_kwargs):
        raise AssertionError("the main base must not load the checker")

    monkeypatch.setattr(mod, "_load_script", fail_loader)

    code = mod.main(["--repo", str(tmp_path), "--base", "HEAD", "--json"])
    output = json.loads(capsys.readouterr().out)

    assert code == 0
    assert any(entry["name"] == mod.CHECK_PR_BASE and entry["status"] == "pass" for entry in output["checks"])


def test_cli_pr_base_synthetic_base_blocks_before_a_pr_is_opened(tmp_path, monkeypatch, capsys):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/changed.md", "changed\n")
    checker = _pr_base_checker()
    monkeypatch.setattr(checker, "list_open_pull_requests", lambda repo, base: [])

    code = mod.main(
        [
            "--repo",
            str(tmp_path),
            "--base",
            "HEAD",
            "--pr-base",
            "dist/far-3529-base",
            "--pr-repository",
            "farnalabs/farna-control",
            "--allow-dirty",
            "--json",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert code == 1
    assert any(entry["check"] == mod.CHECK_PR_BASE for entry in output["blockers"])
    assert any(entry["name"] == mod.CHECK_PR_BASE and entry["status"] == "blocker" for entry in output["checks"])


def test_cli_pr_base_stacked_base_is_ready(tmp_path, monkeypatch, capsys):
    _init_repo(tmp_path)
    _write(tmp_path, "docs/changed.md", "changed\n")
    checker = _pr_base_checker()
    monkeypatch.setattr(checker, "list_open_pull_requests", lambda repo, base: [checker.OpenPullRequest(number=5000, head_ref=base, base_ref="main")])

    code = mod.main(
        [
            "--repo",
            str(tmp_path),
            "--base",
            "HEAD",
            "--pr-base",
            "deliver/far-2-base",
            "--pr-repository",
            "farnalabs/farna-control",
            "--allow-dirty",
            "--json",
        ]
    )
    output = json.loads(capsys.readouterr().out)

    assert code == 0
    assert any(entry["name"] == mod.CHECK_PR_BASE and entry["status"] == "pass" for entry in output["checks"])
