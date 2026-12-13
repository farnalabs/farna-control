"""Tests for the released-version upgrade-stop record (FAR-3154).

The record itself is data; the generator is the source of truth. The freshness
tests need a git clone that carries the published ``bundle-vX.Y.Z`` tags
(``git fetch --tags``); they skip with that reason when the tags are absent.
The query, report and committed-record tests need no network and no database.
"""

from __future__ import annotations

import importlib.util
import itertools
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from farna.schema_release import record
from farna.schema_release.model import ReleaseStop
from farna.schema_release.query import check_upgrade, normalise_version
from farna.schema_release.report import main as report_main
from farna.schema_release.report import render_report

REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_schema_release_stops.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_schema_release_stops_under_test", GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()


def _release_tags_available() -> bool:
    result = subprocess.run(  # noqa: S603 - fixed argv, resolved binary above
        [shutil.which("git") or "git", "-C", str(REPO_ROOT), "tag", "--list", "bundle-v*"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


@pytest.fixture(scope="module")
def generated_versions() -> tuple[str, ...]:
    if not _release_tags_available():
        pytest.skip("bundle-vX.Y.Z tags are not available; run `git fetch --tags` to run the freshness test")
    return GENERATOR.release_versions()


@pytest.fixture(scope="module")
def generated_stops() -> tuple[ReleaseStop, ...]:
    if not _release_tags_available():
        pytest.skip("bundle-vX.Y.Z tags are not available; run `git fetch --tags` to run the freshness test")
    return GENERATOR.build_stops()


@pytest.fixture(scope="module")
def generated_revision_releases() -> tuple[tuple[str, str], ...]:
    if not _release_tags_available():
        pytest.skip("bundle-vX.Y.Z tags are not available; run `git fetch --tags` to run the freshness test")
    return GENERATOR.build_revision_releases()


def test_committed_record_matches_generator(generated_versions: tuple[str, ...], generated_stops: tuple[ReleaseStop, ...]) -> None:
    """The committed record must equal a fresh run of the generator over real tags."""
    assert generated_versions == record.RELEASE_VERSIONS
    assert generated_stops == record.RELEASE_STOPS


def test_committed_revision_map_matches_generator(generated_revision_releases: tuple[tuple[str, str], ...]) -> None:
    """The total revision→release map is regenerated, never hand-edited (FAR-3204)."""
    assert generated_revision_releases == record.REVISION_RELEASES


def test_record_covers_every_genuine_gate_rejection(generated_versions: tuple[str, ...]) -> None:
    """Every migration the gate rejects for a genuine non-additive reason is recorded."""
    tags = [f"bundle-v{version}" for version in generated_versions]
    expected: set[tuple[str, str]] = set()
    for base, head in itertools.pairwise(tags):
        release = head.removeprefix("bundle-v")
        for relative_path in GENERATOR.GATE.added_migration_files(base, head):
            impact = GENERATOR._impact_for_file(head, relative_path)
            if impact is not None:
                expected.add((release, Path(relative_path).stem))

    actual = {(stop.version, stop.migration) for stop in record.RELEASE_STOPS}
    assert actual == expected


def test_annotation_only_rejections_are_not_recorded() -> None:
    """The unannotated-GRANT false-positive class does not create a stop."""
    recorded = {stop.migration for stop in record.RELEASE_STOPS}
    assert "0373_licence_gate" not in recorded
    assert "0374_continuous_improvement" not in recorded
    assert "0370_redact_error_detail_tracebacks" not in recorded


def test_record_versions_are_unique_and_ordered() -> None:
    assert len(record.RELEASE_VERSIONS) == len(set(record.RELEASE_VERSIONS))
    assert list(record.RELEASE_VERSIONS) == sorted(
        record.RELEASE_VERSIONS,
        key=lambda version: tuple(int(part) for part in version.split(".")),
    )


def test_every_stop_names_its_immediate_predecessor() -> None:
    for stop in record.RELEASE_STOPS:
        index = record.RELEASE_VERSIONS.index(stop.version)
        assert index > 0
        assert stop.minimum_upgrade_from == record.RELEASE_VERSIONS[index - 1]
        assert stop.kind
        assert stop.summary
        assert "\n" not in stop.summary
        assert stop.path.endswith(f"{stop.migration}.py")


def test_documented_table_matches_record() -> None:
    docs = (REPO_ROOT / "docs" / "upgrade-process.md").read_text(encoding="utf-8")
    assert GENERATOR.render_docs_block(record.RELEASE_STOPS) in docs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("v0.3.328", "0.3.328"),
        ("bundle-v0.3.328", "0.3.328"),
        (" 0.3.328 ", "0.3.328"),
        ("not-a-version", "not-a-version"),
    ],
)
def test_normalise_version(raw: str, expected: str) -> None:
    assert normalise_version(raw) == expected


@pytest.mark.parametrize(
    ("current", "target", "supported", "steps"),
    [
        # direct: the target stop is directly enterable from its predecessor
        ("v0.3.328", "v0.3.329", True, ()),
        # direct: the target release has several stop migrations but no earlier stop
        ("v0.3.329", "v0.3.330", True, ()),
        # direct: no stop at all between the two releases
        ("bundle-v0.3.332", "v0.3.333", True, ()),
        # direct: the target stop is the immediate predecessor's successor
        ("v0.3.330", "v0.3.331", True, ()),
        # one step-through
        ("v0.3.328", "v0.3.330", False, ("0.3.329", "0.3.330")),
        ("v0.3.329", "v0.3.331", False, ("0.3.330", "0.3.331")),
        # several step-throughs
        ("v0.3.328", "v0.3.332", False, ("0.3.329", "0.3.330", "0.3.331", "0.3.332")),
        # an additive target after an earlier stop is appended as the final step
        ("v0.3.331", "v0.3.334", False, ("0.3.332", "0.3.334")),
        # a non-impacted release is still a required predecessor when a later stop needs it
        ("v0.3.328", "v0.3.335", False, ("0.3.329", "0.3.330", "0.3.331", "0.3.332", "0.3.334", "0.3.335")),
        # target older than current
        ("v0.4.0", "v0.3.335", False, ()),
        # target equal to current
        ("v0.4.0", "v0.4.0", False, ()),
    ],
    ids=[
        "direct_immediate_predecessor",
        "direct_multiple_stop_migrations",
        "direct_no_stop",
        "direct_target_stop_reachable",
        "one_step_through",
        "one_step_through_with_stop_target",
        "several_step_throughs",
        "additive_target_after_stop",
        "non_impacted_predecessor",
        "target_older",
        "target_equal",
    ],
)
def test_check_upgrade_cases(current: str, target: str, supported: bool, steps: tuple[str, ...]) -> None:
    answer = check_upgrade(current, target)
    assert answer.supported is supported
    if steps:
        assert answer.steps == steps
    else:
        assert not answer.steps


def test_unknown_current_release_is_refused() -> None:
    answer = check_upgrade("v9.9.9", "v0.4.0")
    assert answer.supported is False
    assert "unknown current release" in answer.reason
    assert not answer.steps


def test_unknown_target_release_is_refused() -> None:
    answer = check_upgrade("v0.3.328", "v9.9.9")
    assert answer.supported is False
    assert "unknown target release" in answer.reason
    assert not answer.steps


def test_report_entry_point_prints_a_real_historical_case(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = report_main(["--current", "v0.3.328", "--target", "v0.4.0"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "not supported" in captured.out
    assert "step through:" in captured.out
    assert "0.3.329" in captured.out
    assert "0375_eval_collection_pins" in captured.out


def test_report_supported_case_has_no_steps() -> None:
    text = render_report("v0.3.332", "v0.3.333")
    assert "supported:" in text
    assert "step through:" not in text


def test_report_unsupported_case_without_steps() -> None:
    text = render_report("v0.4.0", "v0.3.335")
    assert "not supported:" in text
    assert "step through:" not in text


def test_report_omits_details_for_a_non_impacted_step() -> None:
    text = render_report("v0.3.332", "v0.3.335")
    assert "step through: 0.3.334 -> 0.3.335" in text
    assert "0.3.334 0372_collection_install_owner_team" not in text
    assert "0.3.335 0372_collection_install_owner_team" in text


def test_module_entry_point_runs(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "argv", ["report", "--current", "v0.3.332", "--target", "v0.3.333"])
    sys.modules.pop("farna.schema_release.report", None)
    with pytest.raises(SystemExit) as raised:
        runpy.run_module("farna.schema_release.report", run_name="__main__")
    assert raised.value.code == 0
    assert "supported:" in capsys.readouterr().out


def test_migration_files_at_a_ref_lists_the_versions_directory() -> None:
    """The total-map seed reads the on-chain files, not only the added ones."""
    files = GENERATOR.GATE.migration_files_at("HEAD")
    names = {Path(path).stem for path in files}
    assert "0376_run_events" in names
    assert all(path.startswith(GENERATOR.GATE.MIGRATIONS_DIR + "/") for path in files)


def test_migration_files_at_an_unknown_ref_fails_loudly() -> None:
    with pytest.raises(GENERATOR.GATE.GateError):
        GENERATOR.GATE.migration_files_at("no-such-ref-for-the-map")
