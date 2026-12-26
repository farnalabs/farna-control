"""FAR-2659: every startup path runs the shared alignment guard before migrating.

The guard itself is ``farna.db.alignment`` (unit-tested in ``test_alignment.py``).
These tests pin the WIRING: each entrypoint calls the shared module exactly once,
and does so before it runs any migration, so a database from a newer release is
reported legibly and the entrypoint skips the migration step (including the
pre-upgrade snapshot) instead of reaching alembic's "Can't locate revision"
retry loop.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_GUARD_CALL = "farna.db.alignment"

_ENTRYPOINTS = {
    "backend/entrypoint.sh": ("python -m farna.db.alignment", "alembic upgrade heads"),
    "deploy/supervisor/entrypoint.sh": ("python -m farna.db.alignment", "alembic upgrade heads"),
    # The Fly [release] command is the AUTHORITATIVE migrator (it runs before
    # any machine boots), so it needs the guard too — the entrypoint above is
    # only reached on the later machine boot.
    "deploy/fly/release.sh": ("python3 -m farna.db.alignment", "alembic upgrade heads"),
}

_ALIGNMENT_ENTRYPOINTS = {
    **_ENTRYPOINTS,
    "deploy/fly/entrypoint.sh": ("python3 -m farna.db.alignment", None),
}


def _executable_lines(text: str) -> list[str]:
    """Non-comment, non-blank lines (the explanatory comments name alembic too)."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


@pytest.mark.parametrize(("relative_path", "commands"), sorted(_ENTRYPOINTS.items()))
def test_entrypoint_guards_before_running_migrations(relative_path: str, commands: tuple[str, str]) -> None:
    text = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")
    guard_command, migrate_command = commands
    lines = _executable_lines(text)

    guard_indexes = [index for index, line in enumerate(lines) if guard_command in line]
    migrate_indexes = [index for index, line in enumerate(lines) if migrate_command in line]

    assert guard_indexes, f"{relative_path} must run the shared alignment guard ({guard_command})"
    assert migrate_indexes, f"{relative_path} must still run its migration step ({migrate_command})"
    assert guard_indexes[0] < migrate_indexes[0], f"{relative_path} must run the alignment guard BEFORE migrating"


@pytest.mark.parametrize("relative_path", sorted(_ALIGNMENT_ENTRYPOINTS))
def test_entrypoint_calls_the_shared_guard_exactly_once(relative_path: str) -> None:
    text = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")

    assert text.count(_GUARD_CALL) == 1, f"{relative_path} must contain exactly one shared-guard call, not duplicated logic"


# ---------------------------------------------------------------------------
# FAR-2667 C6: guard THEN snapshot THEN migrate
# ---------------------------------------------------------------------------

_SNAPSHOT_ENTRYPOINTS = {
    # The snapshot step must sit between the release-alignment report and the
    # migration: a database from a NEWER release is reported, the entrypoint
    # skips the whole migration block (snapshot included) so nothing is dumped
    # or migrated, and a snapshot that cannot be taken aborts before anything
    # is migrated.
    "backend/entrypoint.sh": ("python -m farna.db.alignment", "python -m farna.launcher.upgrade", "alembic upgrade heads"),
    "deploy/supervisor/entrypoint.sh": ("python -m farna.db.alignment", "python -m farna.launcher.upgrade", "alembic upgrade heads"),
    # deploy/fly/entrypoint.sh is deliberately ABSENT: its [release] command
    # (deploy/fly/release.sh) is the single migrator and runs before any
    # machine boots, so a boot-time pending probe is always false and a
    # snapshot there could never fire. Fly is the documented exception; see
    # test_compose_restore_wiring.py::TestTheFlyBootCannotTakeTheSnapshot.
}


@pytest.mark.parametrize(("relative_path", "commands"), sorted(_SNAPSHOT_ENTRYPOINTS.items()))
def test_entrypoint_orders_guard_snapshot_migrate(relative_path: str, commands: tuple[str, str, str]) -> None:
    text = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")
    guard_command, snapshot_command, migrate_command = commands
    lines = _executable_lines(text)

    def _first(command: str) -> int:
        return next(index for index, line in enumerate(lines) if command in line)

    assert _first(guard_command) < _first(snapshot_command) < _first(migrate_command), f"{relative_path} must run the alignment guard, then the pre-upgrade snapshot, then the migrations"


@pytest.mark.parametrize("relative_path", sorted(_SNAPSHOT_ENTRYPOINTS))
def test_entrypoint_never_falls_back_to_the_application_role_for_the_dump(relative_path: str) -> None:
    """M11: a dump through DATABASE_URL (NOBYPASSRLS) is row-partial."""
    text = (_REPO_ROOT / relative_path).read_text(encoding="utf-8")

    assert "DATABASE_ADMIN_URL:-$DATABASE_URL" not in text, f"{relative_path} must not fall back to DATABASE_URL for the snapshot"
    assert "\u0024DATABASE_ADMIN_URL" in text
    assert "cannot dump as the owner role" in text


# ---------------------------------------------------------------------------
# FAR-2777: a fresh boot applies the ONE migration command the chain needs
# ---------------------------------------------------------------------------

_ENTRYPOINT = _REPO_ROOT / "backend" / "entrypoint.sh"

#: Each stub records "<name> <args>" then succeeds, so the test can see exactly
#: which migration / psql / uvicorn commands entrypoint.sh actually ran.
_STUB_TEMPLATE = '#!/bin/sh\nprintf \'%s %s\\n\' "{name}" "$*" >> "${{STUB_LOG:?}}"\nexit 0\n'


@pytest.mark.posix_only
def test_fresh_boot_runs_exactly_one_alembic_upgrade_heads(tmp_path: Path) -> None:
    """EXECUTE backend/entrypoint.sh with stubbed binaries (FAR-2777).

    A fresh Compose install could not boot because the entrypoint still ran
    ``alembic upgrade 0001_v2_identity_org`` - a revision that no longer exists -
    plus a psql ``alembic_version`` widening against the retired owner
    role and database. Asserting the shipped text is not enough: the broken phase-2
    ``alembic upgrade heads`` line passes a substring check, so the old pins kept
    passing after ``entrypoint.sh`` was reverted to ``origin/main``. Running the
    real script proves the fresh-boot path reaches uvicorn with exactly one
    migration command and no psql step.
    """
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    for name in ("python", "alembic", "uvicorn", "psql"):
        stub = stub_bin / name
        stub.write_text(_STUB_TEMPLATE.format(name=name), encoding="utf-8", newline="\n")
        stub.chmod(0o755)

    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "HOME": str(tmp_path / "home"),
        # FARNA_CONTROL_SNAPSHOT_DIR is left unset on purpose: the pre-upgrade
        # snapshot adds a ``python -m farna.launcher.upgrade`` call and is not
        # part of the fresh-boot migration contract under test.
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped entrypoint under test
        ["/bin/sh", str(_ENTRYPOINT)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"backend/entrypoint.sh must boot a fresh database; rc={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    alembic_upgrades = [call for call in calls if call.startswith("alembic upgrade")]

    assert alembic_upgrades == ["alembic upgrade heads"], (
        f"backend/entrypoint.sh must run exactly ONE migration command, `alembic upgrade heads`: the pre-FAR-2777 phase-1 `alembic upgrade 0001_v2_identity_org` names a revision that no longer exists and aborts a fresh boot. Observed: {alembic_upgrades!r}"
    )
    assert not [call for call in calls if call.startswith("psql ")], f"backend/entrypoint.sh must not run the retired psql alembic_version widening: migrations/env.py widens version_num itself and the removed step targeted the retired owner role and database. Observed: {calls!r}"
    assert any(call.startswith("uvicorn ") for call in calls), f"backend/entrypoint.sh must reach `exec uvicorn` after migrating; observed {calls!r}"


# ---------------------------------------------------------------------------
# FAR-3132 / ADR 072 Decision 3: the entrypoint SKIP path.
#
# We EXECUTE the shipped entrypoints with stub binaries, so the assertion is
# about what the script actually runs, not what its text looks like. The stub
# `python` answers the alignment report with a canned verdict; the alembic and
# uvicorn stubs record that they ran.
# ---------------------------------------------------------------------------

_BACKEND_ENTRYPOINT = _REPO_ROOT / "backend" / "entrypoint.sh"
_SUPERVISOR_ENTRYPOINT = _REPO_ROOT / "deploy" / "supervisor" / "entrypoint.sh"

#: Stub python: echo the canned alignment verdict for `-m farna.db.alignment
#: --report`, and succeed silently for every other invocation (bootstrap_role,
#: evidence_key). The `${STUB_ALIGN:-}` default keeps the fail-open case empty.
_PYTHON_STUB = """#!/bin/sh
case "$*" in
  *farna.db.alignment*--report*) printf '%s\\n' "${STUB_ALIGN:-}" ;;
esac
exit 0
"""
_LOG_STUB = '#!/bin/sh\nprintf \'%s %s\\n\' "{name}" "$*" >> "${{STUB_LOG:?}}"\nexit 0\n'


def _write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _run_entrypoint(entrypoint: Path, tmp_path: Path, *, align_state: str, extra_env: dict[str, str] | None = None) -> tuple[list[str], str, str]:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    _write_stub(stub_bin, "python", _PYTHON_STUB)
    for name in ("alembic", "uvicorn", "supervisord"):
        _write_stub(stub_bin, name, _LOG_STUB.format(name=name))

    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "STUB_ALIGN": align_state,
        "HOME": str(tmp_path / "home"),
        **(extra_env or {}),
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped entrypoint under test
        ["/bin/sh", str(entrypoint)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"{entrypoint.name} must boot; rc={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return calls, result.stdout, result.stderr


def _alembic_calls(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_backend_entrypoint_skips_migration_when_database_is_ahead(tmp_path: Path) -> None:
    """An image behind the database must SKIP alembic and start the app."""
    calls, _stdout, stderr = _run_entrypoint(_BACKEND_ENTRYPOINT, tmp_path, align_state="ahead")

    assert not _alembic_calls(calls), f"backend/entrypoint.sh must NOT migrate when the database is ahead; observed {calls!r}"
    assert any(call.startswith("uvicorn ") for call in calls), f"backend/entrypoint.sh must still start uvicorn when it skips the migration; observed {calls!r}"
    assert "SKIP MIGRATION" in stderr
    assert "AHEAD" in stderr


@pytest.mark.posix_only
def test_rollback_previous_image_boots_skips_and_serves_when_database_is_ahead(tmp_path: Path) -> None:
    """ADR 072 Decision 1: after a failed upgrade, rolling back to the previous
    image on the forward-migrated schema boots: it skips the migration it does
    not own and starts serving (the pod is ready; see the readiness sub-check)."""
    calls, _stdout, stderr = _run_entrypoint(_BACKEND_ENTRYPOINT, tmp_path, align_state="ahead")

    assert not _alembic_calls(calls)
    assert any(call.startswith("uvicorn ") for call in calls)
    assert "SKIP MIGRATION" in stderr


@pytest.mark.posix_only
def test_backend_entrypoint_migrates_when_database_is_not_ahead(tmp_path: Path) -> None:
    calls, _stdout, stderr = _run_entrypoint(_BACKEND_ENTRYPOINT, tmp_path, align_state="ok")

    assert _alembic_calls(calls) == ["alembic upgrade heads"], f"backend/entrypoint.sh must migrate exactly once when not ahead; observed {calls!r}"
    assert any(call.startswith("uvicorn ") for call in calls), f"backend/entrypoint.sh must start uvicorn after migrating; observed {calls!r}"
    assert "SKIP MIGRATION" not in stderr


@pytest.mark.posix_only
def test_backend_entrypoint_fails_open_when_the_report_is_unreadable(tmp_path: Path) -> None:
    """An unreadable database (empty verdict) still attempts the migration.

    This is the ADR 072 Decision 6 fail-open contract: a transient DB blip must
    never be read as "ahead", so the migration runner reports the real fault.
    """
    calls, _stdout, _stderr = _run_entrypoint(_BACKEND_ENTRYPOINT, tmp_path, align_state="")

    assert _alembic_calls(calls) == ["alembic upgrade heads"], f"an empty verdict must fall through to the migration; observed {calls!r}"


@pytest.mark.posix_only
def test_backend_entrypoint_skips_migration_when_the_job_owns_it(tmp_path: Path) -> None:
    """The Helm chart sets FARNA_CONTROL_SKIP_BOOT_MIGRATION; the pod must honour it."""
    calls, _stdout, stderr = _run_entrypoint(_BACKEND_ENTRYPOINT, tmp_path, align_state="ok", extra_env={"FARNA_CONTROL_SKIP_BOOT_MIGRATION": "1"})

    assert not _alembic_calls(calls), f"backend/entrypoint.sh must NOT migrate when a Job owns the schema; observed {calls!r}"
    assert any(call.startswith("uvicorn ") for call in calls), f"backend/entrypoint.sh must start uvicorn when the Job owns the schema; observed {calls!r}"
    assert "SKIP MIGRATION" in stderr
    assert "FARNA_CONTROL_SKIP_BOOT_MIGRATION" in stderr


@pytest.mark.posix_only
def test_supervisor_entrypoint_skips_migration_when_database_is_ahead(tmp_path: Path) -> None:
    calls, _stdout, stderr = _run_entrypoint(_SUPERVISOR_ENTRYPOINT, tmp_path, align_state="ahead")

    assert not _alembic_calls(calls), f"deploy/supervisor/entrypoint.sh must NOT migrate when the database is ahead; observed {calls!r}"
    assert any(call.startswith("supervisord ") for call in calls), f"deploy/supervisor/entrypoint.sh must still start supervisord; observed {calls!r}"
    assert "SKIP MIGRATION" in stderr


@pytest.mark.posix_only
def test_supervisor_entrypoint_migrates_when_database_is_not_ahead(tmp_path: Path) -> None:
    calls, _stdout, _stderr = _run_entrypoint(_SUPERVISOR_ENTRYPOINT, tmp_path, align_state="ok")

    assert _alembic_calls(calls) == ["alembic upgrade heads"], f"deploy/supervisor/entrypoint.sh must migrate exactly once when not ahead; observed {calls!r}"
    assert any(call.startswith("supervisord ") for call in calls), f"deploy/supervisor/entrypoint.sh must start supervisord; observed {calls!r}"


# ---------------------------------------------------------------------------
# FAR-3132 item 2: the Fly [release] command owns the migration, and the
# per-machine entrypoint must not race it.
# ---------------------------------------------------------------------------

_FLY_TOMLS = (
    _REPO_ROOT / "fly.toml",
    _REPO_ROOT / "deploy" / "fly" / "fly.staging.toml",
)
_FLY_RELEASE = _REPO_ROOT / "deploy" / "fly" / "release.sh"
_FLY_ENTRYPOINT = _REPO_ROOT / "deploy" / "fly" / "entrypoint.sh"


@pytest.mark.parametrize("toml_path", _FLY_TOMLS, ids=[p.name for p in _FLY_TOMLS])
def test_fly_release_command_is_the_single_migrator(toml_path: Path) -> None:
    """Fly runs `release.sh` ONCE, before any machine boots (ADR 072 Decision 3)."""
    import tomllib

    config = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    assert config.get("release", {}).get("command") == "/release.sh", f"{toml_path.name}: the [release] command must be /release.sh (the single migrator)"

    release_lines = _executable_lines(_FLY_RELEASE.read_text(encoding="utf-8"))
    assert any("alembic upgrade heads" in line for line in release_lines), "deploy/fly/release.sh must run the migration (it is the single owner on Fly)"


def test_fly_machine_entrypoint_skips_when_the_release_command_already_migrated() -> None:
    text = _FLY_ENTRYPOINT.read_text(encoding="utf-8")
    assert "Migrations already at head" in text
    assert "release command handled" in text
    executable = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "alembic upgrade heads" not in executable, "the Fly entrypoint must not migrate at boot: /release.sh is the single migration owner"
    assert "for attempt in $(seq 1 10)" not in executable, "the unguarded Fly boot fallback loop must be gone"
    assert "Fly [release] command (/release.sh) is the single migration owner" in text


# ---------------------------------------------------------------------------
# ADR 072 Decision 3: the Fly [release] command SKIPS when the database is
# ahead rather than refusing or failing, so the image starts and serves.
# ---------------------------------------------------------------------------

_FLY_RELEASE_PYTHON_STUB = """#!/bin/sh
printf 'python %s\\n' "$*" >> "${STUB_LOG:?}"
case "$*" in
  *farna.db.alignment*--report*)
    printf '%s\\n' "${STUB_ALIGN:-}"
    exit "${STUB_ALIGN_RC:-0}"
    ;;
esac
exit 0
"""


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("align_state", "expect_migration"),
    [("ahead", False), ("ok", True)],
    ids=["database-ahead-skips", "database-at-head-migrates"],
)
def test_fly_release_skips_migration_when_database_is_ahead(
    tmp_path: Path,
    align_state: str,
    expect_migration: bool,
) -> None:
    """EXECUTE ``deploy/fly/release.sh`` with stubbed binaries.

    The release command is Fly's single migration owner. On an ahead database it
    must skip ``alembic upgrade heads`` and exit 0 (never refuse), so the image
    starts and serves the existing schema (ADR 072 Decision 1/3).
    """
    app_root = tmp_path / "app"
    (app_root / "deploy" / "fly").mkdir(parents=True)
    (app_root / "deploy" / "fly" / "bootstrap_db.py").write_text("pass\n", encoding="utf-8")
    release_tmp = tmp_path / "tmp"
    release_tmp.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    _write_stub(stub_bin, "python3", _FLY_RELEASE_PYTHON_STUB)
    _write_stub(stub_bin, "alembic", _LOG_STUB.format(name="alembic"))

    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "STUB_ALIGN": align_state,
        "HOME": str(tmp_path / "home"),
        "FARNA_CONTROL_APP_ROOT": str(app_root),
        "FARNA_CONTROL_RELEASE_TMP": str(release_tmp),
        "FARNA_CONTROL_VERSION": "0.4.9",
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped release script under test
        ["/bin/bash", str(_FLY_RELEASE)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"deploy/fly/release.sh must exit 0; rc={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    if expect_migration:
        assert any(call.startswith("alembic upgrade heads") for call in calls), f"expected the migration loop to run; calls={calls!r}"
    else:
        assert not _alembic_calls(calls), f"the Fly release command must NOT migrate when the database is ahead; calls={calls!r}"
        assert "SKIP MIGRATION" in result.stderr
        assert "AHEAD" in result.stderr


@pytest.mark.posix_only
def test_fly_release_logs_when_the_alignment_reporter_crash_falls_back(tmp_path: Path) -> None:
    """A reporter crash is not silent: release.sh logs the fallback and migrates."""
    app_root = tmp_path / "app"
    (app_root / "deploy" / "fly").mkdir(parents=True)
    (app_root / "deploy" / "fly" / "bootstrap_db.py").write_text("pass\n", encoding="utf-8")
    release_tmp = tmp_path / "tmp"
    release_tmp.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    _write_stub(stub_bin, "python3", _FLY_RELEASE_PYTHON_STUB)
    _write_stub(stub_bin, "alembic", _LOG_STUB.format(name="alembic"))
    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "STUB_ALIGN": "",
        "STUB_ALIGN_RC": "1",
        "HOME": str(tmp_path / "home"),
        "FARNA_CONTROL_APP_ROOT": str(app_root),
        "FARNA_CONTROL_RELEASE_TMP": str(release_tmp),
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped release script under test
        ["/bin/bash", str(_FLY_RELEASE)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"deploy/fly/release.sh must still proceed; rc={result.returncode}\nstderr:\n{result.stderr}"
    assert "alignment reporter failed" in result.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    assert any(call.startswith("alembic upgrade") for call in calls), f"a reporter crash falls back to the migration loop; calls={calls!r}"


_FLY_ENTRYPOINT_PYTHON_STUB = """#!/bin/sh
printf 'python %s\\n' "$*" >> "${STUB_LOG:?}"
if [ "$1" = "-" ]; then
  body="$(cat)"
  case "$body" in
    *alembic.config*) exit "${STUB_PROBE_RC:-1}" ;;
    *) exit 0 ;;
  esac
fi
case "$*" in
  *farna.launcher.policy*)
    printf 'SLIDING_WINDOW_S=300\\nSLIDING_CRASH_LIMIT=5\\nSLIDING_RESTART_SLEEP_S=1\\n'
    ;;
  *farna.db.alignment*--report*)
    printf '%s\\n' "${STUB_ALIGN:-}"
    ;;
esac
exit 0
"""


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("align_state", "probe_rc", "expected_rc", "expect_serve"),
    [
        ("ahead", "1", 0, True),
        ("ok", "0", 0, True),
        ("ok", "1", 1, False),
    ],
    ids=["database-ahead-serves", "database-at-head-serves", "database-behind-fails-loudly"],
)
def test_fly_entrypoint_serves_ahead_or_at_head_and_refuses_behind_without_migrating(
    tmp_path: Path,
    align_state: str,
    probe_rc: str,
    expected_rc: int,
    expect_serve: bool,
) -> None:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    _write_stub(stub_bin, "python3", _FLY_ENTRYPOINT_PYTHON_STUB)
    for name in ("alembic", "nginx", "uvicorn"):
        _write_stub(stub_bin, name, _LOG_STUB.format(name=name))
    policy_file = tmp_path / "policy.env"
    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "STUB_ALIGN": align_state,
        "STUB_PROBE_RC": probe_rc,
        "HOME": str(tmp_path / "home"),
        "FLY_PROCESS_GROUP": "app",
        "POLICY_ENV_FILE": str(policy_file),
        "PORT": "18000",
    }
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped entrypoint under test
        ["/bin/bash", str(_FLY_ENTRYPOINT)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    alembic_calls = [call for call in calls if call.startswith("alembic upgrade")]
    assert not alembic_calls, f"the Fly boot entrypoint must NEVER run alembic; calls={calls!r}"
    if expect_serve:
        assert result.returncode == 0, f"deploy/fly/entrypoint.sh must boot; rc={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        assert any("nginx" in call for call in calls)
        assert any("uvicorn" in call for call in calls)
        if align_state == "ahead":
            assert "database is AHEAD of this image" in result.stdout
        else:
            assert "Migrations already at head" in result.stdout
    else:
        assert result.returncode != 0, f"a behind database must fail the Fly boot loudly; stdout={result.stdout} stderr={result.stderr}"
        assert "FATAL: the database is NOT at this image's migration head" in result.stderr
        assert "/release.sh" in result.stderr
        assert "single migration owner" in result.stderr
        assert not any("nginx" in call for call in calls)
        assert not any("uvicorn" in call for call in calls)
