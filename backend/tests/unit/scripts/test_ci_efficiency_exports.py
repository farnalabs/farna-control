"""Unit tests for the local JSON exports of scripts/ci_efficiency.py.

Covers the ``--history-out`` association export (confirmed vs cooccurrence) and
the ``--durations-out`` per-file duration export from ``train-evidence-*``
artifacts, including missing and untrusted inputs.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import ci_efficiency
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PR_READY_REF = "origin/dist/pr-ready-v2"
#: Frozen fixture of the history contract at pr_ready b3a735092 on
#: dist/pr-ready-v2, used only when neither scripts/pr_ready.py nor the git
#: ref is available in the checkout (for example a shallow CI clone).
_PR_READY_FIXTURE_ROOTS = ("backend/tests/", "frontend/src/", "frontend/tests/")
_PR_READY_FIXTURE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx")

# ---------------------------------------------------------------------------
# Repo-path normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("backend/src/farna/x.py", "backend/src/farna/x.py"),
        ("./backend/src/x.py", "backend/src/x.py"),
        ("backend\\tests\\test_x.py", "backend/tests/test_x.py"),
        ("`backend/src/ci_efficiency.py`", "backend/src/ci_efficiency.py"),
    ],
)
def test_normalise_repo_path_accepts_repo_relative_paths(raw: str, expected: str) -> None:
    assert ci_efficiency._normalise_repo_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "/etc/passwd",
        "C:\\Windows\\system.ini",
        "backend/../secret.py",
        "backend//double.py",
        "https://example.com/x.py",
        "",
        "   ",
        "../outside.py",
        "backend/src/bad\x00name.py",
        42,
        None,
    ],
    ids=[
        "absolute-posix",
        "windows-drive",
        "parent-escape",
        "empty-segment",
        "url",
        "empty",
        "whitespace",
        "leading-parent",
        "nul-byte",
        "non-string-int",
        "none",
    ],
)
def test_normalise_repo_path_rejects_untrusted_values(raw: Any) -> None:
    assert ci_efficiency._normalise_repo_path(raw) is None


# ---------------------------------------------------------------------------
# Association confidence
# ---------------------------------------------------------------------------


def test_confirmed_pair_requires_same_path_or_convention_link() -> None:
    assert ci_efficiency.is_confirmed_pair("backend/tests/unit/test_x.py", "backend/tests/unit/test_x.py") is True
    assert ci_efficiency.is_confirmed_pair("backend/src/farna/x.py", "backend/tests/unit/test_x.py") is True
    assert ci_efficiency.is_confirmed_pair("backend/src/farna/x.py", "backend/tests/unit/test_x_extra.py") is True
    assert ci_efficiency.is_confirmed_pair("frontend/src/App.vue", "frontend/src/App.spec.ts") is True
    assert ci_efficiency.is_confirmed_pair("scripts/ci_efficiency.py", "backend/tests/unit/scripts/test_ci_efficiency.py") is True


def test_overlap_without_a_convention_link_is_only_cooccurrence() -> None:
    assert ci_efficiency.is_confirmed_pair("backend/src/farna/x.py", "backend/tests/unit/test_other.py") is False
    assert ci_efficiency.is_confirmed_pair("backend/src/farna/x.py", "frontend/src/App.spec.ts") is False
    assert ci_efficiency.is_confirmed_pair("frontend/src/App.vue", "frontend/src/Other.spec.ts") is False
    assert ci_efficiency.is_confirmed_pair("backend/src/farna/__init__.py", "backend/tests/unit/test_init.py") is False


# ---------------------------------------------------------------------------
# build_associations / --history-out
# ---------------------------------------------------------------------------


def _history() -> dict[str, Any]:
    return {
        "runs": [
            {
                "changed_paths": ["backend/src/farna/x.py", "frontend/src/App.vue"],
                "failures": [
                    {"file": "backend/tests/unit/test_x.py", "test": "backend/tests/unit/test_x.py::test_a"},
                    "frontend/src/App.spec.ts::mounts",
                ],
            },
            {
                "changed_paths": ["backend/src/farna/x.py", "docs/ci-efficiency.md"],
                "failures": [
                    {"file": "backend/tests/unit/test_x.py"},
                    {"file": "backend/tests/unit/test_unrelated.py"},
                ],
            },
        ]
    }


def test_build_associations_counts_per_run_and_marks_confidence() -> None:
    result = ci_efficiency.build_associations(_history())

    pairs = {(item["file"], item["test"]): item for item in result["associations"]}
    confirmed = pairs[("backend/src/farna/x.py", "backend/tests/unit/test_x.py")]
    assert confirmed["confidence"] == "confirmed"
    assert confirmed["count"] == 2

    overlap = pairs[("backend/src/farna/x.py", "backend/tests/unit/test_unrelated.py")]
    assert overlap["confidence"] == "cooccurrence"
    assert overlap["count"] == 1

    frontend = pairs[("frontend/src/App.vue", "frontend/src/App.spec.ts")]
    assert frontend["confidence"] == "confirmed"

    doc_overlap = pairs[("docs/ci-efficiency.md", "backend/tests/unit/test_x.py")]
    assert doc_overlap["confidence"] == "cooccurrence"


def test_build_associations_dedupes_pairs_within_one_run() -> None:
    history = {
        "runs": [
            {
                "changed_paths": ["backend/src/a.py", "backend/src/a.py"],
                "failures": ["backend/tests/unit/test_a.py::t", {"file": "backend/tests/unit/test_a.py"}],
            }
        ]
    }

    result = ci_efficiency.build_associations(history)

    assert len(result["associations"]) == 1
    assert result["associations"][0]["count"] == 1


def test_build_associations_drops_untrusted_paths_and_malformed_entries() -> None:
    history = {
        "runs": [
            {
                "changed_paths": ["../evil.py", "/abs.py", 5, "backend/src/good.py"],
                "failures": [{"file": "../evil_test.py"}, {"file": "/abs_test.py"}, 7, "backend/tests/unit/test_good.py::t"],
            },
            "not-a-dict",
        ]
    }

    result = ci_efficiency.build_associations(history)

    assert len(result["associations"]) == 1
    assert result["associations"][0]["file"] == "backend/src/good.py"
    assert result["associations"][0]["test"] == "backend/tests/unit/test_good.py"


def test_build_associations_requires_runs_list() -> None:
    with pytest.raises(ValueError, match="runs"):
        ci_efficiency.build_associations({"no_runs": []})
    with pytest.raises(ValueError, match="runs"):
        ci_efficiency.build_associations([])


def test_history_cli_writes_exact_schema(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    history_in = tmp_path / "history.json"
    history_in.write_text(json.dumps(_history()), encoding="utf-8")
    history_out = tmp_path / "assoc.json"

    code = ci_efficiency.main(["--history-in", str(history_in), "--history-out", str(history_out)])

    assert code == 0
    payload = json.loads(history_out.read_text(encoding="utf-8"))
    assert list(payload) == ["associations"]
    for entry in payload["associations"]:
        assert set(entry) == {"file", "test", "count", "confidence"}
        assert entry["confidence"] in {"confirmed", "cooccurrence"}
        assert isinstance(entry["count"], int)
    assert "History associations:" in capsys.readouterr().out


def test_history_cli_missing_input_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code = ci_efficiency.main(["--history-in", str(tmp_path / "absent.json"), "--history-out", str(tmp_path / "out.json")])

    assert code == 2
    assert "cannot read --history-in" in capsys.readouterr().err


def test_history_cli_non_object_input_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    history_in = tmp_path / "history.json"
    history_in.write_text("[]", encoding="utf-8")

    code = ci_efficiency.main(["--history-in", str(history_in), "--history-out", str(tmp_path / "out.json")])

    assert code == 2
    assert "runs" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# collect_durations / --durations-out
# ---------------------------------------------------------------------------


def _write_evidence(root: Path, artifact: str, payload: Any) -> Path:
    artifact_dir = root / artifact
    artifact_dir.mkdir(parents=True, exist_ok=True)
    path = artifact_dir / "evidence.json"
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_collect_durations_averages_per_file_and_ignores_other_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(
        root,
        "train-evidence-1",
        {
            "tests": [
                {"file": "backend/tests/unit/test_x.py", "seconds": 10, "outcome": "passed"},
                {"file": "backend/tests/unit/test_x.py", "seconds": 30, "outcome": "failed"},
                {"file": "backend/tests/unit/test_y.py", "seconds": 4.5, "outcome": "passed"},
            ]
        },
    )
    _write_evidence(root, "train-evidence-2", {"tests": [{"file": "backend/tests/unit/test_x.py", "seconds": 20, "outcome": "passed"}]})
    _write_evidence(root, "unrelated-artifact", {"tests": [{"file": "backend/tests/unit/test_ignored.py", "seconds": 1, "outcome": "passed"}]})

    durations, tallies = ci_efficiency.collect_durations(root)

    assert durations["backend/tests/unit/test_x.py"] == pytest.approx(20.0)
    assert durations["backend/tests/unit/test_y.py"] == pytest.approx(4.5)
    assert "backend/tests/unit/test_ignored.py" not in durations
    assert tallies["artifacts"] == 2
    assert tallies["tests"] == 4
    assert tallies["untrusted_entries"] == 0


def test_collect_durations_accepts_top_level_artifact_file(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    (root / "train-evidence-9.json").write_text(
        json.dumps({"tests": [{"file": "backend/tests/unit/test_z.py", "seconds": 5, "outcome": "passed"}]}),
        encoding="utf-8",
    )

    durations, tallies = ci_efficiency.collect_durations(root)

    assert durations == {"backend/tests/unit/test_z.py": pytest.approx(5.0)}
    assert tallies["artifacts"] == 1


def test_collect_durations_skips_and_tallies_untrusted_entries(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(
        root,
        "train-evidence-1",
        {
            "tests": [
                {"file": "/abs/test.py", "seconds": 1, "outcome": "passed"},
                {"file": "../escape.py", "seconds": 1, "outcome": "passed"},
                {"file": "backend/tests/unit/test_neg.py", "seconds": -1, "outcome": "passed"},
                {"file": "backend/tests/unit/test_bool.py", "seconds": True, "outcome": "passed"},
                {"file": "backend/tests/unit/test_huge.py", "seconds": 999999, "outcome": "passed"},
                {"file": "backend/tests/unit/test_outcome.py", "seconds": 2, "outcome": "mystery"},
                "not-a-dict",
                {"file": "backend/tests/unit/test_ok.py", "seconds": 7, "outcome": "passed"},
            ]
        },
    )

    durations, tallies = ci_efficiency.collect_durations(root)

    assert durations == {"backend/tests/unit/test_ok.py": pytest.approx(7.0)}
    assert tallies["untrusted_entries"] == 7
    assert tallies["tests"] == 1


def test_collect_durations_skips_unreadable_and_empty_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(root, "train-evidence-broken", "{not json")
    _write_evidence(root, "train-evidence-wrong-shape", {"no_tests": []})
    _write_evidence(root, "train-evidence-empty", {"tests": []})
    (root / "train-evidence-no-files").mkdir()

    durations, tallies = ci_efficiency.collect_durations(root)

    assert not durations
    assert tallies["artifacts"] == 4
    assert tallies["unreadable_artifacts"] == 2
    assert tallies["empty_artifacts"] == 2


def test_durations_cli_writes_sorted_map(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(
        root,
        "train-evidence-1",
        {
            "tests": [
                {"file": "backend/tests/unit/test_b.py", "seconds": 6, "outcome": "passed"},
                {"file": "backend/tests/unit/test_a.py", "seconds": 3, "outcome": "passed"},
            ]
        },
    )
    out = tmp_path / "durations.json"

    code = ci_efficiency.main(["--artifacts-root", str(root), "--durations-out", str(out)])

    assert code == 0
    raw = out.read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert list(payload) == ["backend/tests/unit/test_a.py", "backend/tests/unit/test_b.py"]
    assert payload["backend/tests/unit/test_a.py"] == pytest.approx(3.0)
    assert "Durations:" in capsys.readouterr().out


def test_durations_cli_missing_root_exits_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = ci_efficiency.main(["--artifacts-root", str(tmp_path / "absent"), "--durations-out", str(tmp_path / "out.json")])

    assert code == 2
    assert "does not exist" in capsys.readouterr().err


def test_durations_cli_empty_root_writes_empty_map(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    out = tmp_path / "durations.json"

    code = ci_efficiency.main(["--artifacts-root", str(root), "--durations-out", str(out)])

    assert code == 0
    assert not json.loads(out.read_text(encoding="utf-8"))
    assert "0 artifact(s)" in capsys.readouterr().out


def test_durations_artifact_too_large_is_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(root, "train-evidence-big", {"tests": [{"file": "backend/tests/unit/test_big.py", "seconds": 1, "outcome": "passed"}]})
    monkeypatch.setattr(ci_efficiency, "MAX_ARTIFACT_BYTES", 5)

    durations, tallies = ci_efficiency.collect_durations(root)

    assert not durations
    assert tallies["unreadable_artifacts"] == 1


def test_symlink_escaping_the_artifacts_root_is_not_read(tmp_path: Path) -> None:
    """A symlink inside an artifact pointing outside the root is untrusted."""
    root = tmp_path / "artifacts"
    artifact = root / "train-evidence-link"
    artifact.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"tests": [{"file": "backend/tests/unit/test_out.py", "seconds": 1, "outcome": "passed"}]}), encoding="utf-8")
    link = artifact / "evidence.json"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not available on this platform")

    durations, tallies = ci_efficiency.collect_durations(root)

    assert not durations
    assert tallies["escaped_entries"] == 1


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_render_report_surfaces_every_metric_section() -> None:
    job = ci_efficiency.Job(name="Test", conclusion="success", minutes=10.0)
    attempt = ci_efficiency.Attempt(number=1, conclusion="success", jobs=(job,), jobs_available=True)
    run = ci_efficiency.WorkflowRun(
        run_id=1,
        workflow="ci",
        event="pull_request",
        status="completed",
        conclusion="success",
        created_at=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
        attempt_count=1,
        attempts=(attempt,),
    )
    report = ci_efficiency.compute_metrics(
        [run],
        merged_prs=1,
        since=datetime(2026, 12, 14, 0, 0, tzinfo=UTC),
        until=datetime(2026, 12, 15, 0, 0, tzinfo=UTC),
        fetch_stats=ci_efficiency._FetchStats(),
        sample={"runs_examined": 1, "ci": {"runs_truncated": 0, "listing_truncated": False}, "train": {"runs_truncated": 0}},
    )
    report["workflow_audit"] = {
        "checks": [],
        "within_workflow_duplicates": [],
        "cross_workflow_parity": [],
        "installs": [],
        "cached_jobs": {},
        "repeated_lines_within_job": [],
        "errors": [],
    }

    rendered = ci_efficiency.render_report(report)

    assert "First-attempt outcomes" in rendered
    assert "Runner minutes" in rendered
    assert "Throughput and repeated spend" in rendered
    assert "Workflow audit (static)" in rendered
    assert "Per merged PR:" in rendered


def test_render_audit_only_lists_duplicates_and_installs() -> None:
    audit = {
        "workflows": ["ci.yml"],
        "jobs": {"ci.yml": 2},
        "cached_jobs": {"ci.yml": 1},
        "multiple_workflow_occurrences": ["frontend-lint"],
        "within_workflow_guards": ["frontend-build"],
        "within_workflow_duplicates": [
            {
                "check": "backend-ruff",
                "occurrences": [{"workflow": "ci.yml", "jobs": ["lint", "other"]}],
                "rationale": "duplicate",
            }
        ],
        "installs": [
            {
                "install": "uv-sync",
                "occurrences": [{"workflow": "ci.yml", "jobs": ["lint"]}],
                "occurrence_count": 1,
                "classification": "per-job-isolation",
            }
        ],
        "repeated_lines_within_job": [],
        "errors": [],
    }

    rendered = ci_efficiency.render_audit_only(audit)

    assert "backend-ruff" in rendered
    assert "frontend-lint" in rendered
    assert "frontend-build" in rendered
    assert "uv-sync" in rendered
    assert "Multiple-workflow occurrences (not assumed intentional)" in rendered


def test_history_cli_non_utf8_input_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    history_in = tmp_path / "history.json"
    history_in.write_bytes(b"\xff\xfe\x00\x01")

    code = ci_efficiency.main(["--history-in", str(history_in), "--history-out", str(tmp_path / "out.json")])

    assert code == 2
    assert "cannot read --history-in" in capsys.readouterr().err


def test_history_cli_unwritable_output_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    history_in = tmp_path / "history.json"
    history_in.write_text(json.dumps({"runs": []}), encoding="utf-8")

    code = ci_efficiency.main(["--history-in", str(history_in), "--history-out", str(tmp_path)])

    assert code == 2
    assert "cannot write" in capsys.readouterr().err


def test_durations_cli_unwritable_output_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(root, "train-evidence-1", {"tests": [{"file": "backend/tests/unit/test_a.py", "seconds": 3, "outcome": "passed"}]})

    code = ci_efficiency.main(["--artifacts-root", str(root), "--durations-out", str(tmp_path)])

    assert code == 2
    assert "cannot write" in capsys.readouterr().err


def test_history_filters_to_pr_ready_compatible_test_roots_and_suffixes() -> None:
    """pr_ready rejects a whole history file on one bad test entry, so drop it here."""
    history = {
        "runs": [
            {
                "changed_paths": ["backend/src/x.py"],
                "failures": [
                    {"file": "backend/tests/unit/test_x.py"},
                    {"file": "frontend/src/App.spec.ts"},
                    {"file": "frontend/src/App.spec.tsx"},
                    {"file": "frontend/src/App.spec.jsx"},
                    {"file": "scripts/test_x.py"},
                    {"file": "backend/tests/unit/test_x.txt"},
                ],
            }
        ]
    }

    result = ci_efficiency.build_associations(history)

    exported_tests = {entry["test"] for entry in result["associations"]}
    assert exported_tests == {
        "backend/tests/unit/test_x.py",
        "frontend/src/App.spec.ts",
        "frontend/src/App.spec.tsx",
        "frontend/src/App.spec.jsx",
    }
    for entry in result["associations"]:
        assert entry["test"].startswith(ci_efficiency.SUPPORTED_TEST_ROOTS)
        assert entry["test"].endswith(ci_efficiency.SUPPORTED_TEST_SUFFIXES)


def test_supported_test_contract_matches_pr_ready_history_contract() -> None:
    assert ci_efficiency.SUPPORTED_TEST_ROOTS == _PR_READY_FIXTURE_ROOTS
    assert ci_efficiency.SUPPORTED_TEST_SUFFIXES == _PR_READY_FIXTURE_SUFFIXES
    assert ci_efficiency.PR_READY_TEST_SUFFIXES == ci_efficiency.SUPPORTED_TEST_SUFFIXES


def _load_pr_ready_from_repo_or_ref(tmp_path: Path) -> ModuleType | None:
    """Load scripts/pr_ready.py from the working tree or the dist/pr-ready-v2 ref."""
    local = _REPO_ROOT / "scripts" / "pr_ready.py"
    sources: list[str] = []
    if local.is_file():
        sources.append(local.read_text(encoding="utf-8"))
    try:
        git_show = subprocess.run(  # noqa: S603 - fixed argv: git show of a pinned ref in this repo
            ["git", "-C", str(_REPO_ROOT), "show", f"{_PR_READY_REF}:scripts/pr_ready.py"],  # noqa: S607 - git on PATH
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        git_show = None
    if git_show is not None and git_show.returncode == 0 and git_show.stdout.strip():
        sources.append(git_show.stdout)
    for index, source in enumerate(sources):
        candidate = tmp_path / f"pr_ready_candidate_{index}.py"
        candidate.write_text(source, encoding="utf-8")
        spec = importlib.util.spec_from_file_location(f"pr_ready_history_roundtrip_{index}", candidate)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except (OSError, SyntaxError, ImportError):
            continue
        if callable(getattr(module, "load_history", None)):
            return module
    return None


def _fixture_safe_repo_relative(rel: str) -> bool:
    if not rel or rel.startswith("/"):
        return False
    if len(rel) >= 2 and rel[1] == ":" and rel[0].isalpha():
        return False
    if rel.startswith("\\\\"):
        return False
    return ".." not in Path(rel).parts


def _fixture_load_history(path: Path, repo: Path) -> list[dict[str, Any]]:
    """Frozen copy of pr_ready load_history on dist/pr-ready-v2 (b3a735092)."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("associations"), list):
        raise ValueError("history JSON must be an object with an associations list")
    associations: list[dict[str, Any]] = []
    for index, entry in enumerate(payload["associations"]):
        if not isinstance(entry, dict):
            raise ValueError(f"associations[{index}] is not an object")
        file = entry.get("file")
        test = entry.get("test")
        count = entry.get("count")
        confidence = entry.get("confidence")
        if not isinstance(file, str) or not isinstance(test, str):
            raise ValueError(f"associations[{index}] needs string file and test")
        file = file.replace("\\", "/")
        test = test.replace("\\", "/")
        if not _fixture_safe_repo_relative(file) or not _fixture_safe_repo_relative(test):
            raise ValueError(f"associations[{index}] has an unsafe path")
        if not test.startswith(_PR_READY_FIXTURE_ROOTS) or not test.endswith(_PR_READY_FIXTURE_SUFFIXES):
            raise ValueError(f"associations[{index}] test is not under a test root")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValueError(f"associations[{index}] count must be a positive integer")
        if not isinstance(confidence, str) or confidence not in {"confirmed", "cooccurrence"}:
            raise ValueError(f"associations[{index}] confidence must be confirmed or cooccurrence")
        if not (repo / test).is_file():
            continue
        associations.append({"file": file, "test": test, "count": count, "confidence": confidence})
    return associations


def test_pr_ready_history_roundtrip_accepts_exported_tsx_and_jsx_associations(tmp_path: Path) -> None:
    """ci_efficiency output must load through pr_ready --history unchanged."""
    history = {
        "runs": [
            {
                "changed_paths": ["frontend/src/App.tsx", "frontend/src/Legacy.jsx"],
                "failures": [
                    {"file": "frontend/src/App.spec.tsx"},
                    {"file": "frontend/src/Legacy.test.jsx"},
                    {"file": "frontend/src/component.test.tsx"},
                    {"file": "backend/tests/unit/test_x.py"},
                ],
            }
        ]
    }

    associations = ci_efficiency.build_associations(history)
    exported_tests = {entry["test"] for entry in associations["associations"]}
    assert {"frontend/src/App.spec.tsx", "frontend/src/Legacy.test.jsx"} <= exported_tests

    repo = tmp_path / "repo"
    for test_path in exported_tests:
        target = repo / test_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    history_out = tmp_path / "associations.json"
    history_out.write_text(json.dumps(associations), encoding="utf-8")

    pr_ready = _load_pr_ready_from_repo_or_ref(tmp_path)
    loaded = _fixture_load_history(history_out, repo) if pr_ready is None else pr_ready.load_history(str(history_out), repo)

    assert {entry["test"] for entry in loaded} == exported_tests


def test_collect_durations_accepts_train_evidence_schema_version_one(tmp_path: Path) -> None:
    """A payload shaped like scripts/train_evidence.py output is read."""
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(
        root,
        "train-evidence-1",
        {
            "schema_version": 1,
            "shard": "backend-unit-1",
            "suite": "python",
            "summarised": {"tests_count": 1, "counts": {"passed": 1, "failed": 0, "error": 0, "skipped": 0}, "total_seconds": 2.5, "has_failures": False, "failing_files": []},
            "tests": [{"file": "backend/tests/unit/test_x.py", "seconds": 2.5, "outcome": "passed"}],
        },
    )

    durations, tallies = ci_efficiency.collect_durations(root)

    assert durations == {"backend/tests/unit/test_x.py": pytest.approx(2.5)}
    assert tallies["unreadable_artifacts"] == 0


def test_collect_durations_rejects_unsupported_schema_version(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    _write_evidence(
        root,
        "train-evidence-1",
        {"schema_version": 2, "tests": [{"file": "backend/tests/unit/test_x.py", "seconds": 2.5, "outcome": "passed"}]},
    )
    _write_evidence(
        root,
        "train-evidence-2",
        {"schema_version": "1", "tests": [{"file": "backend/tests/unit/test_y.py", "seconds": 2.5, "outcome": "passed"}]},
    )
    _write_evidence(
        root,
        "train-evidence-3",
        {"schema_version": 1.0, "tests": [{"file": "backend/tests/unit/test_z.py", "seconds": 2.5, "outcome": "passed"}]},
    )

    durations, tallies = ci_efficiency.collect_durations(root)

    assert not durations
    assert tallies["unreadable_artifacts"] == 3


# ---------------------------------------------------------------------------
# CLI path confinement (pythonsecurity:S8707)
# ---------------------------------------------------------------------------


def test_safe_local_path_rejects_path_outside_permitted_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setattr(ci_efficiency, "_allowed_local_roots", lambda: (allowed.resolve(),))

    with pytest.raises(ValueError, match="outside the permitted roots"):
        ci_efficiency._safe_local_path(tmp_path / "outside.json", "--history-in")


def test_history_cli_rejects_input_outside_permitted_roots(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"runs": []}), encoding="utf-8")
    monkeypatch.setattr(ci_efficiency, "_allowed_local_roots", lambda: (allowed.resolve(),))

    code = ci_efficiency.main(["--history-in", str(outside)])

    assert code == 2
    err = capsys.readouterr().err
    assert "cannot read --history-in" in err
    assert "outside the permitted roots" in err


def test_history_cli_rejects_output_outside_permitted_roots(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    history_in = allowed / "history.json"
    history_in.write_text(json.dumps({"runs": []}), encoding="utf-8")
    monkeypatch.setattr(ci_efficiency, "_allowed_local_roots", lambda: (allowed.resolve(),))

    code = ci_efficiency.main(["--history-in", str(history_in), "--history-out", str(tmp_path / "out.json")])

    assert code == 2
    err = capsys.readouterr().err
    assert "cannot write" in err
    assert "outside the permitted roots" in err


def test_workflows_dir_outside_permitted_roots_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setattr(ci_efficiency, "_allowed_local_roots", lambda: (allowed.resolve(),))

    code = ci_efficiency.main(["--workflows-dir", str(tmp_path / "outside-workflows")])

    assert code == 2
    err = capsys.readouterr().err
    assert "--workflows-dir" in err
    assert "outside the permitted roots" in err


def test_summary_file_outside_permitted_roots_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    workflows = allowed / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text("name: CI\njobs: {}\n", encoding="utf-8")
    monkeypatch.setattr(ci_efficiency, "_allowed_local_roots", lambda: (allowed.resolve(),))

    code = ci_efficiency.main(["--workflows-dir", str(workflows), "--summary-file", str(tmp_path / "summary.md")])

    assert code == 2
    err = capsys.readouterr().err
    assert "cannot append to --summary-file" in err
    assert "outside the permitted roots" in err


def test_durations_root_outside_permitted_roots_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setattr(ci_efficiency, "_allowed_local_roots", lambda: (allowed.resolve(),))

    code = ci_efficiency.main(["--artifacts-root", str(tmp_path / "outside-artifacts")])

    assert code == 2
    err = capsys.readouterr().err
    assert "--artifacts-root" in err
    assert "outside the permitted roots" in err


def test_duration_outcomes_match_train_evidence_contract() -> None:
    assert frozenset({"passed", "failed", "error", "skipped"}) == ci_efficiency.KNOWN_OUTCOMES
    assert ci_efficiency.SUPPORTED_EVIDENCE_SCHEMA_VERSION == 1
