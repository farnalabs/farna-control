"""Contract tests for the Docker Compose upgrade/failure/recovery harness.

ADR 072 makes schema/release skew a reported fact, never a boot refusal. The
harness probes the predecessor's alignment contract so it stays valid for both
older published images (exit 78 + REFUSED line) and images carrying ADR 072
(boot, skip the migration they do not own, and serve). It still asserts the
documented recovery end to end: the new release's verified pre-upgrade snapshot,
the shipped ``compose-restore.sh`` restore, and the previous release serving the
data written before the upgrade.

Each contract case below breaks exactly one link of that chain and requires the
leg to fail; the happy-path cases pin the exact evidence sequences a reader sees
for both predecessor contracts.
"""

from __future__ import annotations

import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from farna.db import alignment

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "verify_compose_upgrade_rollback.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/verify_compose_upgrade_rollback.py)")

loader = SourceFileLoader("verify_compose_upgrade_rollback", str(script_path))
spec = spec_from_file_location("verify_compose_upgrade_rollback", script_path, loader=loader)
if spec is None:
    raise RuntimeError("Could not load verify_compose_upgrade_rollback.py")
module = module_from_spec(spec)
sys.modules["verify_compose_upgrade_rollback"] = module
loader.exec_module(module)

Evidence = module.Evidence
Matrix = module.Matrix
ValidationError = module.ValidationError
build_compose_command = module.build_compose_command
validate_tag = module.validate_tag
safe_project_name = module._safe_project_name

#: The real startup failure the published image emits for a 28-byte SECRET_KEY
#: (backend/src/farna/settings.py::_secret_key_is_strong, surfaced by pydantic).
SECRET_KEY_FAILURE = "pydantic_core._pydantic_core.ValidationError: 1 validation error for Settings\nsecret_key\n  Value error, SECRET_KEY must be at least 32 bytes; got 28\n"

#: What the container's own stdout/stderr actually carries: the entrypoint's
#: echoes and supervisord's own INFO lines. The backend child's output is
#: redirected to its log files, so this never holds the startup failure.
CONTAINER_LOG_BODY = "Running database migrations...\nStarting supervisord...\n"

_RESTORE_STDOUT = (
    "Verifying snapshot /backups/pre-upgrade-dump-v1.1.0-20260101-101500 before touching anything...\n"
    'Stopping the writers (compose service "farna-control")...\n'
    "Restoring /backups/pre-upgrade-dump-v1.1.0-20260101-101500 ...\n"
    "\n"
    "Restore complete. Writers stay stopped.\n"
    "\n"
    "Start the previous release with:\n"
    "  ./compose-rollback.sh <previous-version>   (e.g. ./compose-rollback.sh v0.3.0)\n"
    "No automatic restart was performed.\n"
)


class Flow:
    """A fake docker/compose world that models the whole matrix.

    One attribute per contract link, so a test breaks exactly one thing. The
    fake keeps DATABASE STATE (``db_state``) and APPLICATION STATE (``mode``)
    separately, because the leg's whole point is that they diverge: the database
    can be migrated forward while the application is stopped.
    """

    def __init__(self) -> None:
        self.before: tuple[str, ...] = ("0355_old",)
        self.after: tuple[str, ...] = ("0359_new",)
        self.restored: tuple[str, ...] = self.before
        self.snapshot_path = "/backups/pre-upgrade-dump-v1.1.0-20260101-101500"
        self.snapshot_lines: list[str] = [
            "Running database migrations...",
            f"{module._SNAPSHOT_VERIFIED_PREFIX}{self.snapshot_path}",
            f"  {module._RESTORE_COMMAND_PREFIX}./{module._RESTORE_HELPER} --confirm {self.snapshot_path}",
            "",
        ]
        self.no_snapshot_lines: list[str] = [
            "Running database migrations...",
            f"{module._NO_SNAPSHOT_MARKER} (fresh database or no migration pending) — see the line above.",
        ]
        self.upgrade_log_lines: list[str] = self.snapshot_lines
        self.guard_rc: int = module._EXIT_DATABASE_AHEAD
        self.guard_message: str = ""
        self.guard_module_present = True
        self.guard_probe_stderr = "ModuleNotFoundError: No module named 'farna.db.alignment'\n"
        self.predecessor_contract = "reports"
        self.contract_probe_rc: int | None = None
        self.contract_probe_text: str | None = None
        self.serving_status = "200"
        self.predecessor_version = "1.0.0"
        self.row_in_db = False
        self.lose_row_after_restore = False
        self.snapshot_dir_present = True
        self.running_services = ""
        self.restore_rc = 0
        self.restore_stdout = _RESTORE_STDOUT
        self.rollback_rc = 0
        self.failed_upgrade_healthy = False
        self.db_state = "none"
        self.mode = "none"
        self.calls: list[tuple[str, ...]] = []
        self.envs: list[dict[str, str]] = []
        self.restore_calls: list[tuple[str, ...]] = []

    def refusal_text(self) -> str:
        revisions = ", ".join(self.after)
        return (
            f"{module._REFUSAL_PREFIX}{revisions} is not known to this release (farna-control {self.predecessor_version}); "
            "migrations are forward-only, so this release will not run against a database from a newer release. "
            f"Recover with: {module._DOCUMENTED_RESTORE_COMMAND} and then start the release that owns the database, "
            "or deploy that release."
        )

    def _revisions(self) -> tuple[str, ...]:
        if self.db_state == "restored":
            return self.restored
        if self.db_state == "after":
            return self.after
        return self.before

    def _treaty_report_text(self) -> str:
        return "DATABASE AHEAD: database release 0.4.10 is ahead of this image (0.4.9) by 1 release(s); this image boots and serves the existing schema without migrating (ADR 072 Decision 3)."

    def _contract_probe(self) -> SimpleNamespace:
        if self.contract_probe_rc is not None:
            return SimpleNamespace(returncode=self.contract_probe_rc, stdout=(self.contract_probe_text or "") + "\n", stderr="")
        if self.predecessor_contract == "refuses":
            return SimpleNamespace(returncode=module._EXIT_DATABASE_AHEAD, stdout=self.refusal_text() + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout=self._treaty_report_text() + "\n", stderr="")

    def _curl_status(self) -> str:
        if self.mode == "broken" and not self.failed_upgrade_healthy:
            return "502"
        if self.mode == "serving-newer":
            return self.serving_status
        return "200"

    def _logs(self) -> str:
        if self.mode == "upgraded":
            return "\n".join(self.upgrade_log_lines) + "\n"
        if self.mode == "broken":
            return CONTAINER_LOG_BODY
        if self.mode == "rolled-back":
            return "Starting supervisord...\n"
        return ""

    def _psql(self, statement: str) -> SimpleNamespace:
        if "INSERT INTO rc_matrix_upgrade_probe" in statement:
            self.row_in_db = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "SELECT note FROM rc_matrix_upgrade_probe" in statement:
            present = self.row_in_db and not (self.db_state == "restored" and self.lose_row_after_restore)
            return SimpleNamespace(returncode=0, stdout=(module._PROBE_VALUE + "\n") if present else "", stderr="")
        if "SELECT version_num" in statement:
            return SimpleNamespace(returncode=0, stdout="\n".join(self._revisions()) + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def _guard(self) -> SimpleNamespace:
        message = self.guard_message or self.refusal_text()
        return SimpleNamespace(returncode=self.guard_rc, stdout=message + "\n", stderr="")

    def _helper(self, argv: tuple[str, ...]) -> SimpleNamespace:
        helper = Path(argv[1]).name
        if helper == module._RESTORE_HELPER:
            self.restore_calls.append(argv)
            if self.restore_rc == 0:
                self.db_state = "restored"
            return SimpleNamespace(returncode=self.restore_rc, stdout=self.restore_stdout, stderr="")
        if helper == module._ROLLBACK_HELPER:
            if self.rollback_rc == 0:
                self.mode = "rolled-back"
            return SimpleNamespace(returncode=self.rollback_rc, stdout="Starting the previous release\n", stderr="")
        return SimpleNamespace(returncode=127, stdout="", stderr=f"unexpected helper: {argv!r}")

    def runner(self, argv: list[str], **kwargs: Any) -> SimpleNamespace:
        call = tuple(argv)
        self.calls.append(call)
        self.envs.append(kwargs.get("env") or {})
        env = kwargs.get("env") or {}
        if argv[0] == "curl":
            return SimpleNamespace(returncode=0, stdout=self._curl_status(), stderr="")
        if Path(argv[0]).stem in {"bash", "sh"}:
            return self._helper(call)
        if argv[0] != "docker":
            return SimpleNamespace(returncode=127, stdout="", stderr=f"unexpected command: {argv!r}")
        if "config" in argv:
            tag = env.get("TAG", "")
            return SimpleNamespace(returncode=0, stdout=f"image: ghcr.io/farnalabs/farna-control:{tag}\nSECRET_KEY: intentionally-invalid-secret", stderr="")
        if "run" in argv:
            if "--entrypoint" in argv and "python" in argv:
                if "-m" in argv and "farna.db.alignment" in argv:
                    return self._contract_probe()
                if self.guard_module_present:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr=self.guard_probe_stderr)
            if "--entrypoint" in argv and "farna-control" in argv:
                return SimpleNamespace(returncode=0, stdout=f"farna-control {self.predecessor_version}\n", stderr="")
            return self._guard()
        if "exec" in argv and "postgres" in argv:
            return self._psql(argv[-1])
        if "exec" in argv and any("test -d" in arg for arg in argv):
            return SimpleNamespace(returncode=0 if self.snapshot_dir_present else 1, stdout="", stderr="")
        if "exec" in argv:
            body = SECRET_KEY_FAILURE if argv[-1].endswith("backend.err.log") else ""
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        if "logs" in argv:
            return SimpleNamespace(returncode=0, stdout=self._logs(), stderr="")
        if "ps" in argv:
            return SimpleNamespace(returncode=0, stdout=self.running_services, stderr="")
        if "stop" in argv:
            self.mode = "stopped"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "up" in argv:
            if "--force-recreate" in argv:
                self.mode = "broken"
            elif env.get("TAG") == "v1.0.0":
                if self.mode == "stopped" and self.db_state == "after":
                    self.mode = "serving-newer"
                else:
                    self.mode = "healthy"
                    self.db_state = "before"
            else:
                self.mode = "upgraded"
                self.db_state = "after"
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _flow(tmp_path: Path) -> Flow:
    """A happy-path fake with the shipped helpers materialised beside the compose file."""
    flow = Flow()
    (tmp_path / module._RESTORE_HELPER).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (tmp_path / module._ROLLBACK_HELPER).write_text("#!/bin/sh\n", encoding="utf-8")
    return flow


@pytest.fixture(autouse=True)
def _posix_shells(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve bash/sh deterministically so the suite is host-independent.

    The matrix resolves a real host shell only to launch the shipped helpers;
    the fake runner never executes one. Windows has no POSIX sh on PATH, so the
    verdict must not depend on the machine running the tests.
    """
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/usr/bin/{name}")


def _matrix(tmp_path: Path, runner: Any, *, timeout: int = 5, evidence_dir: Path | None = None) -> Any:
    return Matrix(
        compose_file=tmp_path / "docker-compose.prod.yml",
        compose_dir=tmp_path,
        env_file=tmp_path / ".env",
        project_name="proof-123",
        old_tag="v1.0.0",
        new_tag="v1.1.0",
        evidence=Evidence(evidence_dir if evidence_dir is not None else tmp_path / "evidence"),
        port="18080",
        timeout=timeout,
        runner=runner,
    )


def _named_evidence_path(message: str) -> Path:
    """Extract the evidence path a failure message names after ``see ``."""
    named = message.rsplit("see ", 1)[1].strip()
    path = Path(named)
    return path if path.is_absolute() else Path.cwd() / path


def _rows(matrix: Any) -> dict[str, dict[str, Any]]:
    transcript = matrix.evidence.transcript.read_text(encoding="utf-8").splitlines()
    return {json.loads(line)["name"]: json.loads(line) for line in transcript}


def _row_text(matrix: Any, rows: dict[str, dict[str, Any]], name: str) -> str:
    return (matrix.evidence.directory / rows[name]["stdout"]).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Contract pins: the harness mirrors the shipped guard and recovery contract
# ---------------------------------------------------------------------------


def test_documented_restore_command_matches_the_guard_contract() -> None:
    """The refusal check must pin the string the shipped guard actually emits."""
    assert module._DOCUMENTED_RESTORE_COMMAND == alignment.RECOVERY_COMMAND


def test_exit_status_matches_the_guard_contract() -> None:
    assert module._EXIT_DATABASE_AHEAD == alignment.EXIT_DATABASE_AHEAD


def test_refusal_prefix_matches_the_guard_message() -> None:
    result = alignment.check_alignment({"9999_future"}, {"0001_baseline"})
    assert alignment.format_refusal(result).startswith(module._REFUSAL_PREFIX)


def test_a_missing_helper_shell_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unresolvable shell must fail loudly, never fall through to a bare name."""
    monkeypatch.setattr(module.shutil, "which", lambda _name: None)

    with pytest.raises(ValidationError, match="is not on PATH"):
        module._helper_shell("bash")


# ---------------------------------------------------------------------------
# The happy path: the exact sequence and the evidence a reader sees
# ---------------------------------------------------------------------------


def test_matrix_records_the_documented_recovery_transitions(tmp_path: Path) -> None:
    """ADR 072 predecessor (the default): boots and serves the newer schema."""
    flow = _flow(tmp_path)
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    matrix.run()

    rows = _rows(matrix)
    assert list(rows) == [
        "docker-version",
        "compose-config-old",
        "compose-config-invalid-secret",
        "clean-install-old",
        "clean-install-ready-attempt-1",
        "clean-install-ready-assertion",
        "database-revisions-before-upgrade",
        "write-pre-upgrade-row",
        "pre-upgrade-row-before-upgrade",
        "upgrade-new",
        "upgrade-ready-attempt-1",
        "upgrade-ready-assertion",
        "upgrade-logs",
        "upgrade-snapshot-presence",
        "upgrade-snapshot-assertion",
        "database-revisions-after-upgrade",
        "failed-upgrade",
        "failed-upgrade-not-ready-attempt-1",
        "failed-upgrade-not-ready-assertion",
        "failed-upgrade-backend-log-stdout-attempt-1",
        "failed-upgrade-backend-log-stderr-attempt-1",
        "failed-upgrade-logs",
        "bad-release-stop",
        "app-running-check",
        "predecessor-alignment-guard-probe",
        "predecessor-alignment-contract-probe",
        "predecessor-version",
        "predecessor-on-newer-database",
        "predecessor-ready-attempt-1",
        "predecessor-ready-assertion",
        "database-revisions-after-alignment-check",
        "alignment-serves-assertion",
        "restore-pre-upgrade-snapshot",
        "restore-outcome",
        "database-revisions-after-restore",
        "start-previous-release",
        "rollback-ready-attempt-1",
        "rollback-ready-assertion",
        "pre-upgrade-row-after-recovery",
        "rollback-logs",
    ]

    # The artefact a reader opens must show the snapshot, the ADR 072 contract
    # probe and serves assertion, the restore outcome and the data assertion -
    # not just a green summary.
    assert flow.snapshot_path in _row_text(matrix, rows, "upgrade-snapshot-assertion")
    assert f"./{module._RESTORE_HELPER} --confirm {flow.snapshot_path}" in _row_text(matrix, rows, "upgrade-snapshot-assertion")
    assert flow._treaty_report_text() in _row_text(matrix, rows, "predecessor-alignment-contract-probe")
    probe_argv = rows["predecessor-alignment-contract-probe"]["argv"]
    assert "farna.db.alignment" in probe_argv
    assert "--report" not in probe_argv, "the capability probe must use the default mode (exit 78 legacy vs exit 0 reporter)"
    assert "readiness HTTP 200" in _row_text(matrix, rows, "alignment-serves-assertion")
    assert "Restore complete. Writers stay stopped." in _row_text(matrix, rows, "restore-outcome")
    assert module._ROLLBACK_HELPER in _row_text(matrix, rows, "restore-outcome")
    assert rows["pre-upgrade-row-after-recovery"]["returncode"] == 0

    assert matrix.result_line.startswith("PASS ")
    assert "previous release served the newer schema (ADR 072)" in matrix.result_line
    assert "restore pre-upgrade snapshot" in matrix.result_line


def test_legacy_predecessor_refusal_contract_is_still_asserted(tmp_path: Path) -> None:
    """Older published images (pre-ADR-072) still refuse with exit 78."""
    flow = _flow(tmp_path)
    flow.predecessor_contract = "refuses"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    matrix.run()

    rows = _rows(matrix)
    assert list(rows) == [
        "docker-version",
        "compose-config-old",
        "compose-config-invalid-secret",
        "clean-install-old",
        "clean-install-ready-attempt-1",
        "clean-install-ready-assertion",
        "database-revisions-before-upgrade",
        "write-pre-upgrade-row",
        "pre-upgrade-row-before-upgrade",
        "upgrade-new",
        "upgrade-ready-attempt-1",
        "upgrade-ready-assertion",
        "upgrade-logs",
        "upgrade-snapshot-presence",
        "upgrade-snapshot-assertion",
        "database-revisions-after-upgrade",
        "failed-upgrade",
        "failed-upgrade-not-ready-attempt-1",
        "failed-upgrade-not-ready-assertion",
        "failed-upgrade-backend-log-stdout-attempt-1",
        "failed-upgrade-backend-log-stderr-attempt-1",
        "failed-upgrade-logs",
        "bad-release-stop",
        "app-running-check",
        "predecessor-alignment-guard-probe",
        "predecessor-alignment-contract-probe",
        "predecessor-version",
        "previous-image-on-newer-database",
        "guard-refusal-assertion",
        "database-revisions-after-guard-refusal",
        "restore-pre-upgrade-snapshot",
        "restore-outcome",
        "database-revisions-after-restore",
        "start-previous-release",
        "rollback-ready-attempt-1",
        "rollback-ready-assertion",
        "pre-upgrade-row-after-recovery",
        "rollback-logs",
    ]
    assert flow.refusal_text() in _row_text(matrix, rows, "predecessor-alignment-contract-probe")
    assert flow.refusal_text() in _row_text(matrix, rows, "guard-refusal-assertion")
    assert "guard refusal (exit 78)" in matrix.result_line


def test_the_helpers_run_inside_the_matrix_project(tmp_path: Path) -> None:
    """A helper on a different compose project would restore an EMPTY database."""
    flow = _flow(tmp_path)
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    matrix.run()

    assert len(flow.restore_calls) == 1
    restore_index = flow.calls.index(flow.restore_calls[0])
    restore_env = flow.envs[restore_index]
    assert restore_env["COMPOSE_PROJECT_NAME"] == "proof-123"
    assert restore_env["COMPOSE_FILE"] == str(tmp_path / "docker-compose.prod.yml")
    assert restore_env["TAG"] == "v1.1.0"

    rollback_call = next(call for call in flow.calls if Path(call[0]).stem == "sh" and call[2] == "v1.0.0")
    rollback_env = flow.envs[flow.calls.index(rollback_call)]
    assert rollback_env["COMPOSE_PROJECT_NAME"] == "proof-123"


def test_the_documented_restore_is_given_the_snapshot_the_release_printed(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    matrix.run()

    assert flow.restore_calls[0][-1] == flow.snapshot_path


# ---------------------------------------------------------------------------
# Failure condition 1: the verified snapshot is missing
# ---------------------------------------------------------------------------


def test_the_leg_fails_when_the_upgrade_never_reports_a_snapshot(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.upgrade_log_lines = ["Running database migrations...", "Starting supervisord..."]
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="did not report a verified pre-upgrade snapshot"):
        matrix.run()


def test_the_leg_fails_when_a_migrated_database_has_no_snapshot(tmp_path: Path) -> None:
    """The release migrated the database but documented "no snapshot needed"."""
    flow = _flow(tmp_path)
    flow.upgrade_log_lines = flow.no_snapshot_lines
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="took no verified pre-upgrade snapshot"):
        matrix.run()

    assert not flow.restore_calls


def test_the_leg_fails_when_the_printed_snapshot_is_absent(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.snapshot_dir_present = False
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="directory is not present"):
        matrix.run()


# ---------------------------------------------------------------------------
# Failure condition 2: the restore command is not the documented one
# ---------------------------------------------------------------------------


def test_the_leg_fails_when_the_printed_restore_command_is_not_documented(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.upgrade_log_lines = [
        "Running database migrations...",
        f"{module._SNAPSHOT_VERIFIED_PREFIX}{flow.snapshot_path}",
        f"  {module._RESTORE_COMMAND_PREFIX}docker compose run --rm farna-control restore {flow.snapshot_path}",
        "",
    ]
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="documented recovery command"):
        matrix.run()


def test_the_leg_fails_when_the_restore_helper_is_not_shipped(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    (tmp_path / module._RESTORE_HELPER).unlink()
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="documented recovery helper is missing"):
        matrix.run()


def test_the_leg_fails_when_the_restore_did_not_report_completion(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.restore_stdout = "Restoring ...\n"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="did not report completion"):
        matrix.run()


def test_the_leg_fails_when_the_restore_does_not_print_the_rollback_helper(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.restore_stdout = "Restore complete. Writers stay stopped.\n"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="did not print the shipped start command"):
        matrix.run()


# ---------------------------------------------------------------------------
# Failure condition 3: the guard does not refuse
# ---------------------------------------------------------------------------


def test_the_leg_fails_when_the_guard_does_not_refuse(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.predecessor_contract = "refuses"
    flow.guard_rc = 1
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="must refuse a database migrated by a newer release with exit 78"):
        matrix.run()


def test_the_leg_fails_when_the_refusal_exits_elsewhere(tmp_path: Path) -> None:
    """An alembic 'Can't locate revision' crash is not the documented refusal."""
    flow = _flow(tmp_path)
    flow.predecessor_contract = "refuses"
    flow.guard_rc = 0
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="it exited 0"):
        matrix.run()


def test_the_leg_fails_when_the_refusal_names_the_wrong_revision(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.predecessor_contract = "refuses"
    flow.guard_message = f"{module._REFUSAL_PREFIX}0000_stale is not known to this release (farna-control {flow.predecessor_version}); Recover with: {module._DOCUMENTED_RESTORE_COMMAND}"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="must name the database revision and the running release version"):
        matrix.run()


def test_the_leg_fails_when_the_refusal_omits_the_documented_restore(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.predecessor_contract = "refuses"
    flow.guard_message = f"{module._REFUSAL_PREFIX}{', '.join(flow.after)} is not known to this release (farna-control {flow.predecessor_version}); migrations are forward-only."
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="must name the documented recovery command"):
        matrix.run()


def test_the_leg_fails_when_the_stack_is_still_running(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.running_services = module._APP_SERVICE
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="bad release is still running"):
        matrix.run()


def test_an_undecidable_guard_probe_fails_closed(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.guard_module_present = False
    flow.guard_probe_stderr = "PermissionError: cannot read site-packages\n"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="could not determine whether the predecessor image ships"):
        matrix.run()


def test_a_contract_probe_that_cannot_answer_fails_closed(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.contract_probe_rc = 2
    flow.contract_probe_text = "unexpected error"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="could not determine the predecessor's alignment contract"):
        matrix.run()


def test_an_exit_78_contract_probe_without_a_refusal_line_fails_closed(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.contract_probe_rc = module._EXIT_DATABASE_AHEAD
    flow.contract_probe_text = "some other error"
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="without exactly one"):
        matrix.run()


def test_a_reporter_contract_predecessor_must_become_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_READY_MINIMUM_WAIT_SECONDS", 0)
    flow = _flow(tmp_path)
    flow.serving_status = "503"
    matrix = _matrix(tmp_path, flow.runner, timeout=0)

    with pytest.raises(ValidationError, match="predecessor-ready: expected ready"):
        matrix.run()


# ---------------------------------------------------------------------------
# Failure condition 4: the pre-upgrade row is gone after the recovery
# ---------------------------------------------------------------------------


def test_the_leg_fails_when_the_pre_upgrade_row_is_gone(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.lose_row_after_restore = True
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="missing or changed after the recovery"):
        matrix.run()


def test_the_leg_fails_when_the_restore_did_not_revert_the_database(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.restored = flow.after
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    with pytest.raises(ValidationError, match="database-revisions-after-restore"):
        matrix.run()


# ---------------------------------------------------------------------------
# Applicability: a predecessor that predates the guard, and a no-migration pair
# ---------------------------------------------------------------------------


def test_a_predecessor_without_the_guard_is_recorded_as_not_applicable(tmp_path: Path) -> None:
    """bundle-v0.3.330 is the first image that ships FAR-2659.

    The refusal cannot be asserted against an image that predates the guard; the
    recovery is still proven end to end, and the evidence says exactly why the
    refusal row is absent.
    """
    flow = _flow(tmp_path)
    flow.guard_module_present = False
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    matrix.run()

    rows = _rows(matrix)
    assert rows["guard-refusal-assertion"]["outcome"] == "guard-refusal-not-applicable"
    assert "previous-image-on-newer-database" not in rows
    assert "restore-pre-upgrade-snapshot" in rows
    assert matrix.result_line.startswith("PASS ")
    assert "guard refusal" not in matrix.result_line


def test_a_pair_without_a_migration_records_recovery_not_required(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.after = flow.before
    flow.upgrade_log_lines = flow.no_snapshot_lines
    matrix = _matrix(tmp_path, flow.runner, timeout=10)

    matrix.run()

    rows = _rows(matrix)
    assert rows["recovery-not-required"]["outcome"] == "recovery-not-required"
    assert "restore-pre-upgrade-snapshot" not in rows
    assert "start-previous-release" in rows
    assert matrix.result_line.startswith("PASS ")


# ---------------------------------------------------------------------------
# Existing legs keep their coverage
# ---------------------------------------------------------------------------


def test_validate_tag_rejects_moving_tags() -> None:
    with pytest.raises(ValidationError, match="immutable"):
        validate_tag("latest", name="tag")
    with pytest.raises(ValidationError, match="empty"):
        validate_tag("  ", name="tag")


@pytest.mark.parametrize("value", ["proof-123", "farna-control-upgrade-4321", "A1_b2"])
def test_safe_project_name_accepts_bounded_values(value: str) -> None:
    assert safe_project_name(value) == value


@pytest.mark.parametrize("value", ["", "-oops", "has space", "semi;colon", "--privileged"])
def test_safe_project_name_rejects_argv_injection(value: str) -> None:
    with pytest.raises(ValidationError, match="letters, numbers, and hyphens"):
        safe_project_name(value)


def test_build_compose_command_is_project_isolated(tmp_path: Path) -> None:
    command = build_compose_command(tmp_path / "docker-compose.prod.yml", "proof-123", "up", "-d")
    assert command[:6] == [
        "docker",
        "compose",
        "-p",
        "proof-123",
        "-f",
        str(tmp_path / "docker-compose.prod.yml"),
    ]
    assert command[-2:] == ["up", "-d"]


def _child_log_read(stream: str, path: str, *, body: str, returncode: int = 0, stderr: str = "") -> Any:
    return module.ChildLogRead(
        stream=stream,
        path=path,
        result=module.CommandResult(
            f"failed-upgrade-backend-log-{stream}-attempt-1",
            ("docker", "compose", "-p", "proof-123", "exec", "-T", "farna-control", "cat", path),
            returncode,
            body,
            stderr,
        ),
    )


def _child_log_evidence(*, stdout_body: str = "", stderr_body: str = "", stderr_returncode: int = 0) -> Any:
    stdout_path = module._BACKEND_CHILD_LOGS[0][1]
    stderr_path = module._BACKEND_CHILD_LOGS[1][1]
    failing_stderr = "" if stderr_returncode == 0 else 'service "farna-control" is not running'
    return module.ChildLogEvidence(
        reads=(
            _child_log_read("stdout", stdout_path, body=stdout_body),
            _child_log_read(
                "stderr",
                stderr_path,
                body=stderr_body,
                returncode=stderr_returncode,
                stderr=failing_stderr,
            ),
        ),
        attempts=1,
    )


def _container_log(body: str = CONTAINER_LOG_BODY) -> Any:
    return module.CommandResult(
        "failed-upgrade-logs",
        (
            "docker",
            "compose",
            "-p",
            "proof-123",
            "-f",
            "docker-compose.prod.yml",
            "logs",
            "--no-color",
            "--tail=200",
            "farna-control",
        ),
        0,
        body,
        "",
    )


def _unused_runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
    raise AssertionError(f"log-source assertion must not shell out: {argv}")


def test_failed_upgrade_reads_the_backend_child_log_not_the_container_log(tmp_path: Path) -> None:
    """The container log can never satisfy the failure assertion."""
    matrix = _matrix(tmp_path, _unused_runner)
    container_log = _container_log()

    assert module._INVALID_SECRET_KEY_FAILURE not in container_log.stdout
    matrix._assert_failed_upgrade_startup_failure(_child_log_evidence(stderr_body=SECRET_KEY_FAILURE), container_log)


def test_failed_upgrade_rejects_a_child_log_without_the_secret_key_failure(tmp_path: Path) -> None:
    matrix = _matrix(tmp_path, _unused_runner)
    child_logs = _child_log_evidence(stderr_body="ModuleNotFoundError: No module named 'farna'\n")

    with pytest.raises(ValidationError, match="readable but it did not contain the startup failure"):
        matrix._assert_failed_upgrade_startup_failure(child_logs, _container_log())


def test_failed_upgrade_rejects_an_unreadable_child_log(tmp_path: Path) -> None:
    """A stopped container must fail loudly, never pass on the container log."""
    matrix = _matrix(tmp_path, _unused_runner)
    child_logs = _child_log_evidence(stderr_returncode=1)

    with pytest.raises(ValidationError, match="did not stay up") as excinfo:
        matrix._assert_failed_upgrade_startup_failure(child_logs, _container_log())

    message = str(excinfo.value)
    assert "/var/log/supervisor/backend.out.log" in message
    assert "/var/log/supervisor/backend.err.log" in message


def test_failed_upgrade_failure_names_both_log_sources(tmp_path: Path) -> None:
    """A running container with a silent child log is distinguishable from an exited one."""
    matrix = _matrix(tmp_path, _unused_runner)

    with pytest.raises(ValidationError, match="did not contain the expected invalid SECRET_KEY startup failure") as excinfo:
        matrix._assert_failed_upgrade_startup_failure(_child_log_evidence(), _container_log())

    message = str(excinfo.value)
    assert "did not stay up" not in message
    assert "readable but it did not contain the startup failure" in message
    assert "backend.out.log" in message
    assert "backend.err.log" in message
    assert "logs --no-color --tail=200 farna-control" in message
    assert "Starting supervisord..." in message


def test_backend_child_log_poll_waits_for_the_crash_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_CHILD_LOG_POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(module, "_CHILD_LOG_POLL_MAX_SECONDS", 0.01)
    polls = 0

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        nonlocal polls
        if argv[0] == "docker" and "exec" in argv:
            if argv[-1].endswith("backend.out.log"):
                polls += 1
            # The backend has not crashed yet on the first two reads.
            body = SECRET_KEY_FAILURE if polls >= 3 and argv[-1].endswith("backend.err.log") else ""
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    evidence = _matrix(tmp_path, runner)._capture_backend_child_logs()

    assert module._INVALID_SECRET_KEY_FAILURE in evidence.text
    assert evidence.attempts == 3


def test_backend_child_log_poll_stops_at_the_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A silent crash-loop is not polled forever: the deadline ends the read."""
    monkeypatch.setattr(module, "_CHILD_LOG_POLL_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(module, "_CHILD_LOG_POLL_MAX_SECONDS", 0.01)
    monkeypatch.setattr(module, "_CHILD_LOG_MINIMUM_WAIT_SECONDS", 0.0)

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    evidence = _matrix(tmp_path, runner, timeout=0)._capture_backend_child_logs()

    assert module._INVALID_SECRET_KEY_FAILURE not in evidence.text
    assert evidence.attempts >= 1


def test_evidence_redacts_secret_literals(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FARNA_CONTROL_USERS=admin@example.com:admin-password\nODD_CREDENTIAL=not-obvious-secret\n",
        encoding="utf-8",
    )
    secrets = module._secret_values_from_file(env_file)
    assert {"admin@example.com:admin-password", "not-obvious-secret"} <= secrets
    evidence = Evidence(tmp_path / "evidence", secrets=secrets)
    evidence.record(
        module.CommandResult(
            "compose-config",
            ("docker", "compose", "config", "admin@example.com:admin-password"),
            0,
            "FARNA_CONTROL_USERS=admin@example.com:admin-password\n",
            "ODD_CREDENTIAL=not-obvious-secret\n",
        ),
        outcome="success",
    )
    rendered = "\n".join(path.read_text(encoding="utf-8") for path in evidence.directory.iterdir())
    assert "admin@example.com:admin-password" not in rendered
    assert "not-obvious-secret" not in rendered
    assert "[REDACTED]" in rendered


def test_credential_redaction_keeps_operator_tags_and_port(tmp_path: Path) -> None:
    env = {
        "TAG": "v1.1.0",
        "PORT": "18080",
        "COMPOSE_FILE": "/bundle/docker-compose.prod.yml",
        "SECRET_KEY": "super-secret-value",
        "POSTGRES_PASSWORD": "db-password",
        "FARNA_CONTROL_USERS": "admin@example.com:admin-password",
    }
    secrets = module._secret_values(env)
    assert secrets == {"super-secret-value", "db-password"}
    evidence = Evidence(tmp_path / "evidence")
    evidence.add_secrets(secrets)
    evidence.record(
        module.CommandResult(
            "compose-config",
            ("docker", "compose", "config", "http://127.0.0.1:18080/healthz/ready"),
            0,
            ("image: ghcr.io/farnalabs/farna-control:v1.1.0\nSECRET_KEY: super-secret-value\nPOSTGRES_PASSWORD: db-password\n"),
            "",
        ),
        outcome="success",
    )
    rendered = "\n".join(path.read_text(encoding="utf-8") for path in evidence.directory.iterdir())
    assert "ghcr.io/farnalabs/farna-control:v1.1.0" in rendered
    assert "127.0.0.1:18080" in rendered
    assert "super-secret-value" not in rendered
    assert "db-password" not in rendered
    assert "[REDACTED]" in rendered


def test_ready_accepts_proxy_502_for_failed_upgrade(tmp_path: Path) -> None:
    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout="502", stderr="")

    matrix = _matrix(tmp_path, runner, timeout=1)
    assert matrix.ready("failed-upgrade-not-ready", expected=False) is False


def test_evidence_rejects_stale_directory(tmp_path: Path) -> None:
    directory = tmp_path / "evidence"
    directory.mkdir()
    (directory / "RESULT").write_text("old run\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="not empty"):
        Evidence(directory)


def test_ready_polls_transient_connection_refusal(tmp_path: Path) -> None:
    attempts = 0

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return SimpleNamespace(returncode=7, stdout="", stderr="connection refused")
        return SimpleNamespace(returncode=0, stdout="200", stderr="")

    matrix = _matrix(tmp_path, runner, timeout=1)
    assert matrix.ready("startup-ready", expected=True) is True
    assert attempts == 3


def test_ready_times_out_after_transient_connection_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The healthy-start floor is disabled here so the case stays fast."""
    monkeypatch.setattr(module, "_READY_MINIMUM_WAIT_SECONDS", 0)

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=7, stdout="", stderr="connection refused")

    matrix = _matrix(tmp_path, runner, timeout=1)
    with pytest.raises(ValidationError, match="before deadline"):
        matrix.ready("startup-ready", expected=True)


def test_matrix_rejects_a_healthy_failed_upgrade(tmp_path: Path) -> None:
    flow = _flow(tmp_path)
    flow.failed_upgrade_healthy = True
    matrix = _matrix(tmp_path, flow.runner, timeout=1)

    with pytest.raises(ValidationError, match="not ready"):
        matrix.run()


def test_matrix_records_failed_compose_commands_as_failures(tmp_path: Path) -> None:
    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if argv[0] == "docker" and "version" in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="daemon unavailable")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    matrix = _matrix(tmp_path, runner, timeout=10)
    with pytest.raises(ValidationError, match="docker-version failed"):
        matrix.run()
    rows = [json.loads(line) for line in matrix.evidence.transcript.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["returncode"] == 1
    assert rows[0]["outcome"] == "failed:1"


def test_a_failed_command_names_its_cause_and_the_evidence_file_that_exists(tmp_path: Path) -> None:
    """A loud failure must name the cause AND a path an operator can open.

    The evidence files are counter-prefixed (``01-<name>.stderr``); a message
    that says ``evidence/<name>.stderr`` points at a file that does not exist,
    so the real cause is only found by digging through the artefact by hand.
    """

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if argv[0] == "docker" and "version" in argv:
            return SimpleNamespace(
                returncode=2,
                stdout="",
                stderr="Error: Invalid value for '--target-fs': Path '/var/lib/farna/db-volume' is not readable.\n",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    matrix = _matrix(tmp_path, runner, timeout=10)
    with pytest.raises(ValidationError) as excinfo:
        matrix.run()

    message = str(excinfo.value)
    assert "docker-version failed with exit 2" in message
    # The cause is in the message, not only in the evidence directory.
    assert "is not readable" in message
    # The path named in the message IS the file actually written.
    written = matrix.evidence.directory / "01-docker-version.stderr"
    assert written.is_file()
    assert _named_evidence_path(message).resolve() == written.resolve()


def test_a_failed_command_names_a_non_default_evidence_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The named path must follow ``--evidence-dir``, not a hardcoded prefix.

    The documented invocation is ``--evidence-dir evidence/compose-upgrade``.
    A message that hardcodes ``evidence/<stem>.stderr`` names a file that does
    not exist, because the evidence lives one directory deeper.
    """
    monkeypatch.chdir(tmp_path)

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if argv[0] == "docker" and "version" in argv:
            return SimpleNamespace(returncode=2, stdout="", stderr="daemon unavailable\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    evidence_dir = tmp_path / "evidence" / "compose-upgrade"
    matrix = _matrix(tmp_path, runner, timeout=10, evidence_dir=evidence_dir)
    with pytest.raises(ValidationError) as excinfo:
        matrix.run()

    message = str(excinfo.value)
    assert "see evidence/compose-upgrade/01-docker-version.stderr" in message
    written = evidence_dir / "01-docker-version.stderr"
    assert written.is_file()
    assert _named_evidence_path(message).resolve() == written.resolve()


def test_a_failed_command_redacts_the_cause_it_names(tmp_path: Path) -> None:
    """The cause surfaced in a failure message must never leak a credential."""

    def runner(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if argv[0] == "docker" and "version" in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="auth failed for supersecretvalue\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    matrix = _matrix(tmp_path, runner, timeout=10)
    matrix.evidence.add_secrets({"supersecretvalue"})
    with pytest.raises(ValidationError) as excinfo:
        matrix.run()

    message = str(excinfo.value)
    assert "supersecretvalue" not in message
    assert "[REDACTED]" in message
    assert "auth failed" in message


# ---------------------------------------------------------------------------
# FAR-3010: the optional API-seeded upgrade rehearsal
# ---------------------------------------------------------------------------

#: A stand-in admin principal for the scripted fake. The real one is whatever
#: the boot seeder special-cases (see ``backend/src/farna/db/seed.py``); the fake
#: never reaches the seeder, so any address works and this one avoids the
#: retired product name.
_ADMIN_EMAIL = "rehearsal-admin@farna.test"


class ApiRunner:
    """A scripted fake for the API-seeded rehearsal's docker/curl calls."""

    def __init__(
        self,
        *,
        readiness: list[dict[str, Any]] | None = None,
        heads: str = "0373_new (head)\n",
        revisions: str = "0373_new\n",
        api: dict[tuple[str, str], Any] | None = None,
    ) -> None:
        self.readiness = readiness or []
        self.heads = heads
        self.revisions = revisions
        self.api = api or {}
        self.calls: list[list[str]] = []
        self._ready_index = 0

    def __call__(self, argv: list[str], **kwargs: Any) -> SimpleNamespace:
        call = list(argv)
        self.calls.append(call)
        if call[0] == "docker" and "exec" in call:
            if "alembic" in call and "heads" in call:
                return SimpleNamespace(returncode=0, stdout=self.heads, stderr="")
            if "psql" in call:
                return SimpleNamespace(returncode=0, stdout=self.revisions, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if call[0] == "curl":
            url = call[-1]
            if url.endswith("/healthz/ready"):
                body = self.readiness[min(self._ready_index, len(self.readiness) - 1)]
                self._ready_index += 1
                return SimpleNamespace(returncode=0, stdout=json.dumps(body) + "\n200", stderr="")
            method = call[call.index("--request") + 1]
            path = url.split(str(18080), 1)[-1]
            payload = self.api.get((method, path), {})
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload) + "\n200", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _api_matrix(tmp_path: Path, runner: Any, *, timeout: int = 0) -> Any:
    (tmp_path / ".env").write_text(
        f"FARNA_CONTROL_DB_PASSWORD=secret\nFARNA_CONTROL_USERS={_ADMIN_EMAIL}:pw\n",
        encoding="utf-8",
    )
    return Matrix(
        compose_file=tmp_path / "docker-compose.prod.yml",
        compose_dir=tmp_path,
        env_file=tmp_path / ".env",
        project_name="proof-123",
        old_tag="v1.0.0",
        new_tag="v1.1.0",
        evidence=Evidence(tmp_path / "evidence"),
        port="18080",
        timeout=timeout,
        runner=runner,
        seed_api_state=True,
    )


def test_api_state_requires_a_users_entry(tmp_path: Path) -> None:
    """The rehearsal cannot invent a login, so a missing entry is a clear error."""
    (tmp_path / ".env").write_text("FARNA_CONTROL_DB_PASSWORD=secret\n", encoding="utf-8")
    matrix = Matrix(
        compose_file=tmp_path / "docker-compose.prod.yml",
        compose_dir=tmp_path,
        env_file=tmp_path / ".env",
        project_name="proof-123",
        old_tag="v1.0.0",
        new_tag="v1.1.0",
        evidence=Evidence(tmp_path / "evidence"),
        port="18080",
        timeout=1,
        runner=ApiRunner(),
        seed_api_state=True,
    )
    with pytest.raises(ValidationError) as excinfo:
        matrix._seed_admin_credentials()
    assert module._SEED_USERS_ENV in str(excinfo.value)


def test_api_state_parses_password_with_colons(tmp_path: Path) -> None:
    """Only the first colon separates email from password."""
    matrix = _api_matrix(tmp_path, ApiRunner())
    (tmp_path / ".env").write_text(f"FARNA_CONTROL_USERS={_ADMIN_EMAIL}:pw:with:colons\n", encoding="utf-8")
    email, password = matrix._seed_admin_credentials()
    assert email == _ADMIN_EMAIL  # split on the FIRST colon only
    assert password == "pw:with:colons"


def test_new_migration_head_passes_at_head(tmp_path: Path) -> None:
    matrix = _api_matrix(tmp_path, ApiRunner(heads="0373_new (head)\n", revisions="0373_new\n"))
    assert matrix._assert_new_migration_head() == "0373_new"


def test_new_migration_head_fails_when_database_is_behind(tmp_path: Path) -> None:
    """A database left on the old head is exactly the silent upgrade failure."""
    matrix = _api_matrix(tmp_path, ApiRunner(heads="0373_new (head)\n", revisions="0371_old\n"))
    with pytest.raises(ValidationError) as excinfo:
        matrix._assert_new_migration_head()
    assert "0371_old" in str(excinfo.value)


def test_new_migration_head_fails_on_multiple_heads(tmp_path: Path) -> None:
    matrix = _api_matrix(tmp_path, ApiRunner(heads="0372_a (head)\n0373_b (head)\n"))
    with pytest.raises(ValidationError) as excinfo:
        matrix._assert_new_migration_head()
    assert "multi-head" in str(excinfo.value)


def _ready_body(**overrides: str) -> dict[str, Any]:
    checks = {name: {"status": "ok"} for name in module._REQUIRED_READY_CHECKS}
    checks["redis"] = {"status": "ok"}
    checks.update({name: {"status": status} for name, status in overrides.items()})
    aggregate = "ok" if all(check["status"] == "ok" for check in checks.values()) else "degraded"
    return {"status": aggregate, "version": "1.1.0", "checks": checks}


def test_readiness_fully_ok_accepts_a_healthy_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_READY_ALL_OK_MINIMUM_WAIT_SECONDS", 0)
    matrix = _api_matrix(tmp_path, ApiRunner(readiness=[_ready_body()]))
    body = matrix._assert_readiness_fully_ok()
    assert body["status"] == "ok"


def test_readiness_fully_ok_fails_on_a_degraded_named_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 200 with dispatcher_reconcile degraded must not count as fully ready."""
    monkeypatch.setattr(module, "_READY_ALL_OK_MINIMUM_WAIT_SECONDS", 0)
    matrix = _api_matrix(tmp_path, ApiRunner(readiness=[_ready_body(dispatcher_reconcile="degraded")]))
    with pytest.raises(ValidationError) as excinfo:
        matrix._assert_readiness_fully_ok()
    assert "dispatcher_reconcile" in str(excinfo.value)


def test_api_json_redacts_the_runtime_bearer_token(tmp_path: Path) -> None:
    """The access token is generated at runtime, so it must be redacted explicitly."""
    runner = ApiRunner(api={("GET", "/api/v1/auth/me"): {"email": _ADMIN_EMAIL}})
    matrix = _api_matrix(tmp_path, runner)
    matrix._api_json("api-me", "GET", "/api/v1/auth/me", token="runtime-bearer-token")
    transcript = matrix.evidence.transcript.read_text(encoding="utf-8")
    assert "runtime-bearer-token" not in transcript
    assert "[REDACTED]" in transcript


_LOGIN_TOKEN = "leaky-login-access-token-UNIQUE"
_REHEARSAL_PASSWORD = "RehearsalPassw0rd-UNIQUE"


def _full_api_state_map(token: str) -> dict[tuple[str, str], Any]:
    """Every API call the seed + post-upgrade re-read flow makes, keyed by (method, path)."""
    org, schema, pipeline, run = "org-1", "schema-1", "pipeline-1", "run-1"
    return {
        ("POST", "/api/v1/auth/login"): {"access_token": token},
        ("GET", "/api/v1/auth/me"): {"email": _ADMIN_EMAIL, "org_role": "admin"},
        ("POST", "/api/v1/schemas"): {"id": schema, "name": "rehearsal-output"},
        ("POST", "/api/v1/pipelines"): {"id": pipeline, "organisation_id": org, "name": "rehearsal-pipeline"},
        ("PUT", f"/api/v1/pipelines/{pipeline}/graph"): {},
        ("POST", "/api/v1/runs"): {},
        ("GET", f"/api/v1/runs?pipeline_id={pipeline}"): {"items": [{"run_id": run, "run_number": 1, "status": "awaiting_human"}]},
        ("GET", f"/api/v1/pipelines/{pipeline}"): {"id": pipeline, "organisation_id": org, "name": "rehearsal-pipeline"},
        ("GET", f"/api/v1/schemas/{schema}"): {"id": schema, "name": "rehearsal-output"},
        ("GET", f"/api/v1/runs/{run}"): {"id": run, "status": "awaiting_human"},
    }


def _write_seeded_env(tmp_path: Path, password: str) -> None:
    (tmp_path / ".env").write_text(
        f"FARNA_CONTROL_DB_PASSWORD=db-secret\nFARNA_CONTROL_USERS={_ADMIN_EMAIL}:{password}\n",
        encoding="utf-8",
    )


def _evidence_text(directory: Path) -> str:
    return "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in sorted(directory.iterdir()) if path.is_file())


def test_api_seed_and_read_flow_never_leaks_the_login_credentials(tmp_path: Path) -> None:
    """The seed -> upgrade -> re-read flow must not write the split password or token to evidence."""
    runner = ApiRunner(api=_full_api_state_map(_LOGIN_TOKEN))
    matrix = _api_matrix(tmp_path, runner)
    _write_seeded_env(tmp_path, _REHEARSAL_PASSWORD)

    seeded = matrix._seed_api_state()
    matrix._assert_api_state_readable(seeded)

    assert seeded == {
        "email": _ADMIN_EMAIL,
        "organisation_id": "org-1",
        "schema_id": "schema-1",
        "pipeline_id": "pipeline-1",
        "run_id": "run-1",
    }

    evidence_text = _evidence_text(matrix.evidence.directory)
    assert _REHEARSAL_PASSWORD not in evidence_text, "the split admin password must never reach the evidence directory"
    assert _LOGIN_TOKEN not in evidence_text, "the access_token from the login response must be redacted before the stdout artefact is written"
    assert "[REDACTED]" in evidence_text

    rows = [json.loads(line) for line in matrix.evidence.transcript.read_text(encoding="utf-8").splitlines() if line.strip()]
    names = {row["name"] for row in rows}
    assert {"api-login", "api-login-after-upgrade", "api-get-schema-after-upgrade"} <= names


def test_api_state_readable_fails_when_the_schema_is_not_readable(tmp_path: Path) -> None:
    """The docstring says every seeded object is re-read, so a missing schema must fail the leg."""
    api = _full_api_state_map(_LOGIN_TOKEN)
    api[("GET", "/api/v1/schemas/schema-1")] = {"id": "different-schema"}
    matrix = _api_matrix(tmp_path, ApiRunner(api=api))
    _write_seeded_env(tmp_path, _REHEARSAL_PASSWORD)

    seeded = matrix._seed_api_state()
    with pytest.raises(ValidationError) as excinfo:
        matrix._assert_api_state_readable(seeded)
    assert "schema-1" in str(excinfo.value)
