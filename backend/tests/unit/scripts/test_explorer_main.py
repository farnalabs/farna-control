"""FAR-2707 - the explorer entry point: has_new, issue dedupe and the agent seam."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from explorer import main as explorer_main

REPO_ROOT = Path(__file__).resolve().parents[4]
EXPLORER_CONFIG = REPO_ROOT / "configs" / "nightly-explorer.json"
FIXTURE = REPO_ROOT / "scripts" / "explorer" / "fixtures" / "raw-evidence.jsonl"


class GhRecorder:
    """Record gh invocations and answer them like the real CLI."""

    def __init__(self, listed: list[dict[str, object]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.listed = listed or []

    def __call__(self, argv: list[str], *, body: str | None = None) -> str:
        self.calls.append(list(argv))
        if argv[1] == "list":
            return json.dumps(self.listed)
        if argv[1] == "create":
            return "https://github.com/farnalabs/farna-control/issues/7\n"
        return ""

    def verbs(self) -> list[str]:
        return [call[1] for call in self.calls]


def test_upsert_issue_creates_when_nothing_matches() -> None:
    gh = GhRecorder()

    outcome = explorer_main.upsert_issue(repo="farnalabs/farna-control", prefix="[nightly-explorer]", title="t", body="b", run_gh=gh)

    assert outcome.startswith("created ")
    assert gh.verbs() == ["list", "create"]
    assert "--state" in gh.calls[0]
    assert gh.calls[0][gh.calls[0].index("--state") + 1] == "all"


def test_upsert_issue_reuses_one_match_with_a_comment_and_title_edit() -> None:
    gh = GhRecorder([{"number": 12, "title": "[nightly-explorer] 1 new finding", "state": "OPEN"}])

    outcome = explorer_main.upsert_issue(repo="farnalabs/farna-control", prefix="[nightly-explorer]", title="t2", body="b", run_gh=gh)

    assert outcome == "updated #12"
    assert gh.verbs() == ["list", "comment", "edit"]
    assert gh.calls[1][2] == "12"
    assert gh.calls[2][2] == "12"
    assert "t2" in gh.calls[2]


def test_upsert_issue_reuses_one_of_two_matches() -> None:
    gh = GhRecorder(
        [
            {"number": 21, "title": "[nightly-explorer] later", "state": "OPEN"},
            {"number": 9, "title": "[nightly-explorer] earlier", "state": "OPEN"},
            {"number": 3, "title": "unrelated", "state": "OPEN"},
        ]
    )

    outcome = explorer_main.upsert_issue(repo="farnalabs/farna-control", prefix="[nightly-explorer]", title="t", body="b", run_gh=gh)

    assert outcome == "updated #9"
    assert "create" not in gh.verbs()
    assert gh.calls[1][2] == "9"


def test_upsert_issue_reopens_a_closed_match_instead_of_duplicating() -> None:
    gh = GhRecorder([{"number": 4, "title": "[nightly-explorer] old", "state": "CLOSED"}])

    outcome = explorer_main.upsert_issue(repo="farnalabs/farna-control", prefix="[nightly-explorer]", title="t", body="b", run_gh=gh)

    assert outcome == "updated #4"
    assert gh.verbs() == ["list", "reopen", "comment", "edit"]


def test_has_new_is_not_written_when_no_record_is_valid(tmp_path: Path) -> None:
    raw = tmp_path / "raw.jsonl"
    raw.write_text(json.dumps({"kind": "ok"}) + "\n", encoding="utf-8")
    output = tmp_path / "output.txt"

    exit_code = explorer_main.main(
        [
            "--raw-jsonl",
            str(raw),
            "--config",
            str(EXPLORER_CONFIG),
            "--evidence-dir",
            str(tmp_path / "evidence"),
            "--store",
            str(tmp_path / "store.json"),
            "--github-output",
            str(output),
            "--report-only",
        ]
    )

    assert exit_code == explorer_main.EXIT_FAILURE
    assert not output.exists() or "has_new" not in output.read_text(encoding="utf-8")


def test_the_shipped_fixture_fails_loudly_when_an_error_record_is_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The fixture's last line is an error record the schema rejects.

    Dropping it used to be silent: the store saw no error, ``has_new`` was true
    only because of the valid findings and the run exited 0. A captured error
    that the schema drops must fail the run.
    """

    exit_code = explorer_main.main(
        [
            "--raw-jsonl",
            str(FIXTURE),
            "--evidence-dir",
            str(tmp_path / "evidence"),
            "--store",
            str(tmp_path / "store.json"),
            "--report-only",
        ]
    )

    assert exit_code == explorer_main.EXIT_FAILURE
    assert "captured error record(s) were rejected" in capsys.readouterr().err
    rejected = [json.loads(line) for line in (tmp_path / "evidence" / "rejected.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rejected) == 1
    assert rejected[0]["index"] == 3
    assert rejected[0]["line"] == 4
    assert rejected[0]["kind"] == "error"
    assert rejected[0]["route"] == "/runs"
    assert "missing field: screenshot" in rejected[0]["reason"]
    # The valid records were still written, so a human can triage what survived.
    assert len((tmp_path / "evidence" / "evidence.jsonl").read_text(encoding="utf-8").splitlines()) == 3


def test_a_clean_raw_stream_replays_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def record(**overrides: object) -> dict[str, object]:
        value: dict[str, object] = {
            "run_id": "run-1",
            "build_sha": "abc1234",
            "environment": "control.farna.dev",
            "route": "/runs",
            "action": "navigate",
            "selector": "/runs",
            "step": 1,
            "timestamp": "2026-12-01T03:30:00+00:00",
            "error_signature": "",
            "screenshot": "",
            "console": "",
            "network": "",
            "kind": "ok",
        }
        value.update(overrides)
        return value

    raw = tmp_path / "raw.jsonl"
    raw.write_text(
        "\n".join(
            [
                json.dumps(record()),
                json.dumps(
                    record(
                        kind="error",
                        error_signature="http_500 GET /api/v1/runs",
                        network="500 GET /api/v1/runs",
                        screenshot="screenshots/runs.png",
                        step=2,
                    )
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    exit_code = explorer_main.main(
        [
            "--raw-jsonl",
            str(raw),
            "--evidence-dir",
            str(tmp_path / "evidence"),
            "--store",
            str(tmp_path / "store.json"),
            "--report-only",
            "--print-issue-body",
        ]
    )

    assert exit_code == explorer_main.EXIT_OK, capsys.readouterr().err
    assert "1 new finding(s)" in capsys.readouterr().out
    assert not (tmp_path / "evidence" / "rejected.jsonl").read_text(encoding="utf-8")


def test_the_report_stage_reports_a_recurring_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summary = tmp_path / "evidence" / "summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text(
        json.dumps({"has_new": False, "repeated_count": 2, "issue_title": "t", "issue_body": "b"}),
        encoding="utf-8",
    )
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(explorer_main, "upsert_issue", lambda **kwargs: calls.append(kwargs) or "updated #1")

    exit_code = explorer_main.main(["--stage", "report", "--evidence-dir", str(tmp_path / "evidence"), "--config", str(EXPLORER_CONFIG)])

    assert exit_code == explorer_main.EXIT_OK
    assert len(calls) == 1


def test_evidence_dir_defaults_to_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVIDENCE_DIR", str(tmp_path / "from-env"))
    args = explorer_main.build_parser().parse_args([])

    run_args = explorer_main.build_parser().parse_args(["--evidence-dir", str(tmp_path / "from-env")])
    assert args.evidence_dir == str(tmp_path / "from-env")
    assert run_args.evidence_dir == str(tmp_path / "from-env")


def test_the_issue_prefix_and_cap_come_from_the_config() -> None:
    config = json.loads(EXPLORER_CONFIG.read_text(encoding="utf-8"))
    args = explorer_main.build_parser().parse_args([])

    assert explorer_main._issue_prefix(args, config) == config["issue"]["title_prefix"]
    assert explorer_main._issue_cap(args, config) == config["triage"]["top_n_new_findings"]


def test_an_invalid_agent_timeout_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXPLORER_AGENT_TIMEOUT", "soon")

    with pytest.raises(explorer_main.ExplorerError):
        explorer_main._agent_timeout()


def test_the_default_issue_repo_is_farna_control() -> None:
    assert explorer_main.DEFAULT_REPO == "farnalabs/farna-control"


def test_the_deterministic_driver_is_told_the_schema_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """One source of truth: main.py passes evidence.SCHEMA_VERSION to drive.mjs."""

    monkeypatch.setattr(explorer_main.shutil, "which", lambda name: "node")
    captured: dict[str, list[str]] = {}

    def fake_run(argv: list[str], *, env: dict[str, str] | None = None, timeout: float | None = None) -> int:
        captured["argv"] = argv
        return 0

    monkeypatch.setattr(explorer_main, "_run_process", fake_run)
    args = explorer_main.build_parser().parse_args([])

    assert explorer_main._run_deterministic_driver(args, {}, tmp_path / "raw.jsonl", tmp_path / "shots") == 0
    argv = captured["argv"]
    assert "--schema-version" in argv
    assert argv[argv.index("--schema-version") + 1] == str(explorer_main.evidence.SCHEMA_VERSION)


def test_the_agent_driver_has_a_bounded_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("EXPLORER_AGENT_CMD", "true")
    monkeypatch.setenv("EXPLORER_AGENT_TIMEOUT", "12.5")
    captured: dict[str, object] = {}

    def fake_run(argv: list[str], *, env: dict[str, str] | None = None, timeout: float | None = None) -> int:
        captured["timeout"] = timeout
        return 0

    monkeypatch.setattr(explorer_main, "_run_process", fake_run)
    args = explorer_main.build_parser().parse_args([])

    assert explorer_main._run_agent_driver(args, tmp_path / "raw.jsonl") == 0
    assert captured["timeout"] == 12.5
