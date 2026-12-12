"""Unit tests for bundled-postgres initdb orchestration (FAR-671).

Locks the ADR 031 Decision 8 rules: FIXED bootstrap role, C.UTF-8 locale,
temp-dir + atomic rename (fails if the target exists), the non-empty-dir
refusal (corrupt = missing PG_VERSION + non-empty), argument pinning, the
deterministic pause gate ordering, and the SIGKILL-mid-bootstrap behaviour
via a subprocess + the FARNA_CONTROL_TEST_PAUSE_AT seam (no timing-based kills).
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from subprocess import Popen
from urllib.parse import urlsplit

import pytest

import farna.launcher.initdb as initdb_module
from farna.db.url_utils import APP_ROLE, LEGACY_OWNER_ROLE, OWNER_ROLE, SYSTEM_ROLE
from farna.launcher.initdb import (
    BOOTSTRAP_USERNAME,
    GATE_INITDB_PRE_RENAME,
    INITDB_LOCALE,
    InitdbError,
    adopt_legacy_owner_role,
    assert_supported_platform,
    bootstrap_pgdata,
    initdb_argv,
    postgres_server_argv,
    validate_target_dir,
)
from farna.launcher.platform import is_windows
from tests.unit.launcher.test_launcher_shared import bypass_platform_seams


@pytest.fixture(autouse=True)
def _bypass_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Logic tests run on any OS: bypass the Windows-refusal seam."""
    bypass_platform_seams(monkeypatch, "farna.launcher.initdb")


def _touch(path: Path, name: str = "content.bin") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    target = path / name
    target.write_text("x")
    return target


def _fake_initdb_writes_pg_version(argv: list[str]) -> None:
    """A fake initdb run: the temp cluster materialises with PG_VERSION."""
    tmp_index = argv.index("--pgdata")
    Path(argv[tmp_index + 1], "PG_VERSION").write_text("16\n")


def test_validate_target_missing_is_fresh(tmp_path: Path) -> None:
    assert validate_target_dir(tmp_path / "pgdata") is None  # fresh install accepted


def test_validate_target_empty_dir_is_fresh(tmp_path: Path) -> None:
    target = tmp_path / "pgdata"
    target.mkdir()
    assert validate_target_dir(target) is None  # empty dir accepted


def test_validate_target_refuses_initialised_cluster(tmp_path: Path) -> None:
    target = tmp_path / "pgdata"
    target.mkdir()
    (target / "PG_VERSION").write_text("16\n")
    (target / "global").mkdir()
    with pytest.raises(InitdbError, match="already contains an initialised"):
        validate_target_dir(target)


def test_validate_target_refuses_corrupt_non_empty_dir(tmp_path: Path) -> None:
    target = tmp_path / "pgdata"
    _touch(target)
    with pytest.raises(InitdbError, match="corrupt or interrupted"):
        validate_target_dir(target)


def test_validate_target_refuses_plain_file(tmp_path: Path) -> None:
    target = tmp_path / "pgdata"
    target.write_text("not a dir")
    with pytest.raises(InitdbError, match="not a directory"):
        validate_target_dir(target)


def test_validate_target_refuses_dotfiles_only_dir(tmp_path: Path) -> None:
    # Hidden/dot entries count as content — a dotfiles-only dir is NOT empty.
    target = tmp_path / "pgdata"
    target.mkdir()
    (target / ".stray-dotfile").write_text("x")
    with pytest.raises(InitdbError, match="corrupt or interrupted"):
        validate_target_dir(target)


def test_initdb_argv_pins_every_argument(tmp_path: Path) -> None:
    tmp_pgdata = tmp_path / "tmp"
    pwfile = tmp_path / "pw"
    argv = initdb_argv(tmp_pgdata, tmp_path / "bin", BOOTSTRAP_USERNAME, pwfile)
    assert Path(argv[0]).stem == "initdb"
    assert "--pgdata" in argv
    assert str(tmp_pgdata) in argv
    assert "--username" in argv
    assert BOOTSTRAP_USERNAME in argv
    assert "--locale" in argv
    # The Windows locale seam pins "C" (no POSIX C.UTF-8); see test_platform.py.
    assert ("C" if sys.platform == "win32" else INITDB_LOCALE) in argv
    assert "-L" not in argv
    assert "--auth=scram-sha-256" in argv
    assert "--pwfile" in argv
    assert str(pwfile) in argv


def test_initdb_argv_uses_windows_locale_and_executable_seam(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    tmp_pgdata = tmp_path / "tmp"
    pwfile = tmp_path / "pw"
    monkeypatch.setattr(sys, "platform", "win32")
    argv = initdb_argv(tmp_pgdata, tmp_path / "bin", BOOTSTRAP_USERNAME, pwfile)
    assert argv[argv.index("--locale") + 1] == "C"
    assert "-L" not in argv
    assert argv[0].endswith("initdb.exe")


def test_initdb_argv_windows_pins_the_exact_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2346: the Windows argv is pinned exactly (binary, locale, encoding)."""
    monkeypatch.setattr(sys, "platform", "win32")
    bin_dir = tmp_path / "pg" / "bin"
    tmp_pgdata = tmp_path / "tmp"
    pwfile = tmp_path / "pw"

    argv = initdb_argv(tmp_pgdata, bin_dir, BOOTSTRAP_USERNAME, pwfile)

    assert argv == [
        str(bin_dir / "initdb.exe"),
        "--pgdata",
        str(tmp_pgdata),
        "--username",
        BOOTSTRAP_USERNAME,
        "--locale",
        "C",
        "--auth=scram-sha-256",
        "--pwfile",
        str(pwfile),
        "--encoding",
        "UTF8",
    ]


def test_initdb_argv_posix_has_no_encoding_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The POSIX argv is unchanged: C.UTF-8 already selects UTF8."""
    monkeypatch.setattr(sys, "platform", "linux")

    argv = initdb_argv(tmp_path / "tmp", tmp_path / "bin", BOOTSTRAP_USERNAME, tmp_path / "pw")

    assert "--encoding" not in argv
    assert argv[argv.index("--locale") + 1] == INITDB_LOCALE


def test_bootstrap_role_name_is_fixed_not_os_username() -> None:
    # ADR 031 Decision 8: the bundled cluster's bootstrap role is FIXED -
    # never derived from the OS user running the launcher.
    #
    # FAR-2570: it is the OWNER/migration role. initdb always makes its -U role
    # a SUPERUSER, so it must never be the role the application connects as
    # (that role is farna_control_app: NOSUPERUSER, NOBYPASSRLS).
    assert BOOTSTRAP_USERNAME == OWNER_ROLE
    assert BOOTSTRAP_USERNAME == "farna_control"
    assert BOOTSTRAP_USERNAME != APP_ROLE
    assert BOOTSTRAP_USERNAME != SYSTEM_ROLE


def test_server_argv_pins_endpoint_arguments(tmp_path: Path) -> None:
    pgdata = tmp_path / "pgdata"
    bin_dir = tmp_path / "bin"
    argv = postgres_server_argv(pgdata, "127.0.0.1", 18000, bin_dir)

    # The bundled binary carries the host's executable suffix (FAR-2229's
    # ``binary_name`` seam): POSIX stays the bare "postgres", Windows is
    # "postgres.exe". Both paths are asserted exactly — never a suffix-less
    # match that would accept the wrong host's binary.
    expected_binary = str(bin_dir / ("postgres.exe" if sys.platform == "win32" else "postgres"))
    assert argv == [
        expected_binary,
        "-D",
        str(pgdata),
        "-h",
        "127.0.0.1",
        "-p",
        "18000",
        "-k",
        "",
    ]


def test_server_argv_disables_unix_sockets(tmp_path: Path) -> None:
    """FAR-2581: no Unix socket, so no shared /tmp/.s.PGSQL.<port>.lock to collide on."""
    argv = postgres_server_argv(tmp_path / "pgdata", "127.0.0.1", 15432, tmp_path / "bin")

    socket_flag = argv.index("-k")
    assert not argv[socket_flag + 1]
    assert isinstance(argv[socket_flag + 1], str)


def test_bootstrap_happy_path_records_pinned_invocation_and_promotes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pgdata = tmp_path / "pgdata"
    calls: list[list[str]] = []

    def _recorder(argv: list[str]) -> None:
        calls.append(argv)
        _fake_initdb_writes_pg_version(argv)

    monkeypatch.setattr(initdb_module, "_run_command", _recorder)
    gates: list[str] = []
    result = bootstrap_pgdata(pgdata, password="generated-pw", pause_hook=gates.append)

    assert result == pgdata
    assert pgdata.exists()
    assert (pgdata / "PG_VERSION").exists()
    assert len(calls) == 1
    argv = calls[0]
    assert "--username" in argv
    assert BOOTSTRAP_USERNAME in argv
    assert "--locale" in argv
    assert ("C" if sys.platform == "win32" else INITDB_LOCALE) in argv
    assert "--pgdata" in argv
    # The pinned --pgdata pointed at the TEMP dir, and the temp dir no longer
    # exists (promoted by rename into pgdata).
    tmp_arg = argv[argv.index("--pgdata") + 1]
    assert tmp_arg != str(pgdata)
    assert Path(tmp_arg).exists() is False
    # The pause gate fired AFTER initdb and BEFORE the rename (pgdata only
    # exists now, so the rename came after the gate).
    assert gates == [GATE_INITDB_PRE_RENAME]
    # The pwfile was consumed and removed.
    leftovers = [entry for entry in tmp_path.iterdir() if entry.name.startswith(".initdb-pwfile-")]
    assert not leftovers


def test_bootstrap_refuses_non_empty_target_before_running_initdb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pgdata = tmp_path / "pgdata"
    _touch(pgdata)
    called: list[list[str]] = []
    monkeypatch.setattr(initdb_module, "_run_command", lambda argv: called.append(argv))
    with pytest.raises(InitdbError, match="corrupt or interrupted"):
        bootstrap_pgdata(pgdata, password="pw")
    assert not called  # initdb never ran over the corrupt target


def test_bootstrap_refuses_when_target_appears_mid_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pgdata = tmp_path / "pgdata"
    monkeypatch.setattr(initdb_module, "_run_command", _fake_initdb_writes_pg_version)

    def _hook(_gate: str) -> None:
        # Simulate a concurrent actor creating the target before the rename.
        pgdata.mkdir()

    with pytest.raises(InitdbError, match="appeared mid-bootstrap"):
        bootstrap_pgdata(pgdata, password="pw", pause_hook=_hook)
    # The temp dir was cleaned; the concurrent dir is left alone (never
    # overwritten).
    leftovers = [entry for entry in tmp_path.iterdir() if entry.name.startswith(".initdb-tmp-")]
    assert not leftovers


def test_bootstrap_sweeps_stale_temp_dirs_from_killed_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pgdata = tmp_path / "pgdata"
    stale = tmp_path / ".initdb-tmp-deadbeef"
    _touch(stale, "PG_VERSION")
    monkeypatch.setattr(initdb_module, "_run_command", _fake_initdb_writes_pg_version)
    bootstrap_pgdata(pgdata, password="pw")
    assert stale.exists() is False
    assert (pgdata / "PG_VERSION").exists()


def test_bootstrap_sweeps_stale_pwfiles_from_killed_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A SIGKILLed attempt leaves the plaintext --pwfile behind; the next run
    # must sweep it (a surviving bootstrap password on disk is unacceptable).
    pgdata = tmp_path / "pgdata"
    stale_pwfile = tmp_path / ".initdb-pwfile-deadbeef"
    stale_pwfile.write_text("leaked-bootstrap-password\n")
    monkeypatch.setattr(initdb_module, "_run_command", _fake_initdb_writes_pg_version)
    bootstrap_pgdata(pgdata, password="pw")
    assert stale_pwfile.exists() is False


def test_bootstrap_refuses_unknown_pause_gate_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # FARNA_CONTROL_TEST_PAUSE_AT is a test-only seam: an unknown value (a stale leak
    # from a developer shell) must fail the bootstrap loudly, never silently.
    monkeypatch.setenv("FARNA_CONTROL_TEST_PAUSE_AT", "not_a_registered_gate")
    called: list[list[str]] = []
    monkeypatch.setattr(initdb_module, "_run_command", lambda argv: called.append(argv))
    with pytest.raises(InitdbError, match="not a registered pause gate"):
        bootstrap_pgdata(tmp_path / "pgdata", password="pw")
    assert not called  # initdb never ran under a broken pause seam


def test_promote_cluster_reraises_a_posix_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The POSIX promote failure path is unchanged: the OSError propagates."""
    monkeypatch.setattr(initdb_module, "is_windows", lambda: False)
    tmp_pgdata = tmp_path / "tmp"
    tmp_pgdata.mkdir()

    def _fail(_self: Path, _target: Path) -> None:
        raise OSError("rename failed")

    monkeypatch.setattr(Path, "replace", _fail)
    with pytest.raises(OSError, match="rename failed"):
        initdb_module._promote_cluster(tmp_pgdata, tmp_path / "pgdata")


def test_promote_cluster_maps_a_windows_oserror_to_initdb_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Windows promote failure becomes a clear InitdbError, not a traceback."""
    monkeypatch.setattr(initdb_module, "is_windows", lambda: True)
    tmp_pgdata = tmp_path / "tmp"
    tmp_pgdata.mkdir()

    def _fail(_self: Path, _target: Path) -> None:
        raise OSError("winerror 5")

    monkeypatch.setattr(Path, "replace", _fail)
    with pytest.raises(InitdbError, match="could not promote the fresh cluster"):
        initdb_module._promote_cluster(tmp_pgdata, tmp_path / "pgdata")


def test_run_command_wraps_nonzero_exit_as_initdb_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as subprocess_module

    def _failing_run(*_a: object, **_kw: object) -> None:
        raise subprocess_module.CalledProcessError(returncode=3, cmd=["initdb"])

    monkeypatch.setattr(initdb_module.subprocess, "run", _failing_run)
    with pytest.raises(InitdbError, match="exit code 3"):
        initdb_module._run_command(["initdb", "--pgdata", "x"])


def test_bootstrap_refuses_promotion_when_pg_version_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A "successful" initdb that produced no PG_VERSION must not be promoted.
    pgdata = tmp_path / "pgdata"
    monkeypatch.setattr(initdb_module, "_run_command", lambda argv: None)
    with pytest.raises(InitdbError, match="PG_VERSION"):
        bootstrap_pgdata(pgdata, password="pw")


_DRIVER_SCRIPT = """
import sys
from pathlib import Path

import farna.launcher.initdb as initdb

def _fake_run(argv):
    tmp_index = argv.index("--pgdata")
    Path(argv[tmp_index + 1], "PG_VERSION").write_text("16\\n")

initdb._run_command = _fake_run
initdb.bootstrap_pgdata(Path(sys.argv[1]), password="generated-pw")
print("DONE", flush=True)
"""


def _spawn_driver(pgdata: Path, pause_env: dict[str, str]) -> Popen[str]:
    env = dict(os.environ)
    env.update(pause_env)
    # The driver is bounded: the interactive phase reads the deterministic
    # PAUSED marker (printed before any blocking), and both consumers call
    # proc.wait(timeout=30). Imported as a bare name because subprocess.Popen
    # does not accept a construction-time timeout keyword.
    return Popen(  # noqa: S603 — fixed argv, no user input
        [sys.executable, "-c", _DRIVER_SCRIPT, str(pgdata)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="bundled-postgres bootstrap refuses Windows (TODO(P3))")
def test_sigkill_mid_bootstrap_leaves_no_partial_pgdata(tmp_path: Path) -> None:
    """SIGKILL at the deterministic gate leaves NO half-initialised cluster."""
    pgdata = tmp_path / "pgdata"
    proc = _spawn_driver(pgdata, {"FARNA_CONTROL_TEST_PAUSE_AT": GATE_INITDB_PRE_RENAME})
    try:
        marker = proc.stdout.readline().strip() if proc.stdout else ""
        assert marker == f"PAUSED:{GATE_INITDB_PRE_RENAME}"
        proc.kill()
        _ = proc.wait(timeout=30)
        assert pgdata.exists() is False
        # The SIGKILL orphaned the plaintext --pwfile (the driver was past
        # pwfile creation and before the finally-cleanup rename).
        leftover_pwfiles = list(tmp_path.glob(".initdb-pwfile-*"))
        assert leftover_pwfiles
    finally:
        # Close every Popen pipe: an unclosed stdin is an unraisable
        # ResourceWarning at GC, which the unit suite escalates (the file
        # descriptor leak class) and which fails the test that caused it.
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    # Self-healing: a fresh bootstrap on the same data dir succeeds (stale
    # temp dirs AND the leftover plaintext pwfile swept) — in-process with a
    # fake runner.
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(initdb_module, "_run_command", _fake_initdb_writes_pg_version)
        bootstrap_pgdata(pgdata, password="pw")
    finally:
        monkeypatch.undo()
    assert (pgdata / "PG_VERSION").exists()
    swept_pwfiles = list(tmp_path.glob(".initdb-pwfile-*"))
    assert not swept_pwfiles


@pytest.mark.skipif(sys.platform == "win32", reason="bundled-postgres bootstrap refuses Windows (TODO(P3))")
def test_pause_gate_resume_completes_the_bootstrap(tmp_path: Path) -> None:
    """Resuming from the gate (stdin line) completes the atomic rename."""
    pgdata = tmp_path / "pgdata"
    proc = _spawn_driver(pgdata, {"FARNA_CONTROL_TEST_PAUSE_AT": GATE_INITDB_PRE_RENAME})
    try:
        marker = proc.stdout.readline().strip() if proc.stdout else ""
        assert marker == f"PAUSED:{GATE_INITDB_PRE_RENAME}"
        if proc.stdin:
            proc.stdin.write("go\n")
            proc.stdin.flush()
            proc.stdin.close()
        _ = proc.wait(timeout=30)
        assert pgdata.exists() is True
        assert (pgdata / "PG_VERSION").exists()
    finally:
        # Close every Popen pipe: an unclosed stdin is an unraisable
        # ResourceWarning at GC, which the unit suite escalates (the file
        # descriptor leak class) and which fails the test that caused it.
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def test_bootstrap_runs_the_windows_initdb_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2346: the refusal is gone — a Windows bootstrap runs initdb.exe."""
    # The autouse fixture bypasses the platform guard on Windows hosts; this
    # test re-installs the REAL guard and drives it through the platform seam,
    # so the Windows arm executes on every host (CI runs Linux).
    monkeypatch.setattr(initdb_module, "assert_supported_platform", assert_supported_platform)
    monkeypatch.setattr(initdb_module, "is_windows", lambda: True)
    monkeypatch.setattr(sys, "platform", "win32")
    calls: list[list[str]] = []

    def _recorder(argv: list[str]) -> None:
        calls.append(argv)
        _fake_initdb_writes_pg_version(argv)

    monkeypatch.setattr(initdb_module, "_run_command", _recorder)
    pgdata = tmp_path / "pgdata"

    assert bootstrap_pgdata(pgdata, password="pw") == pgdata
    assert (pgdata / "PG_VERSION").exists()
    assert len(calls) == 1
    argv = calls[0]
    assert argv[0].endswith("initdb.exe")
    assert argv[argv.index("--locale") + 1] == "C"
    assert argv[argv.index("--encoding") + 1] == "UTF8"


def test_assert_supported_platform_accepts_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    # Call the REAL guard imported at module import: the autouse fixture
    # replaces the module attribute with a no-op on Windows hosts. FAR-2346
    # removed the Windows refusal, so the guard is a no-op on every platform.
    monkeypatch.setattr(initdb_module, "is_windows", lambda: True)

    assert assert_supported_platform() is None


def test_assert_supported_platform_accepts_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(initdb_module, "is_windows", lambda: False)

    assert assert_supported_platform() is None


@pytest.mark.skipif(not is_windows(), reason="the bundled initdb.exe is Windows-only")
def test_real_windows_initdb_bootstraps_a_cluster(tmp_path: Path) -> None:
    """Exercise the REAL initdb.exe against the pinned Windows binaries.

    Skips cleanly when no Windows PostgreSQL install is on PATH (the bundled
    binaries live inside the installer payload, not the repo). This is the
    only test that proves the argv/encoding against the real binary; the
    command-construction tests above run everywhere.
    """
    initdb_path = shutil.which("initdb")
    if initdb_path is None:
        pytest.skip("no initdb.exe on PATH (bundled PostgreSQL not installed on this host)")
    pgdata = tmp_path / "pgdata"

    bootstrap_pgdata(pgdata, password="pw", bin_dir=Path(initdb_path).parent)

    assert (pgdata / "PG_VERSION").exists()


# ---------------------------------------------------------------------------
# adopt_legacy_owner_role — pre-FAR-2570 cluster adoption
# ---------------------------------------------------------------------------
class _RoleConn:
    """Minimal asyncpg connection stand-in for the adoption query/DDL."""

    def __init__(self, *, canonical_exists: bool) -> None:
        self.canonical_exists = canonical_exists
        self.executed: list[str] = []
        self.closed = False

    async def fetchval(self, query: str, *args: object) -> int | None:
        assert "pg_roles" in query
        return 1 if self.canonical_exists else None

    async def execute(self, query: str) -> str:
        self.executed.append(query)
        return "ALTER ROLE"

    async def close(self) -> None:
        self.closed = True


def _scram_connector(
    conn: _RoleConn,
    seen: list[str],
    *,
    present: set[str],
    rejected: set[str] | None = None,
) -> object:
    """Role-aware fake of ``asyncpg.connect`` under ``scram-sha-256`` auth.

    Unlike a trust/md5 cluster (which reports an absent role as 28000), a
    scram cluster reports an ABSENT role as ``28P01`` invalid password — the
    exact condition that made the first fresh-install boot fail. ``rejected``
    lets a present role still reject the credential (a real password mismatch).
    """
    import asyncpg

    rejected = rejected or set()

    async def _connect(dsn: str, **_kwargs: object) -> _RoleConn:
        seen.append(dsn)
        role = urlsplit(dsn).username or ""
        if role not in present or role in rejected:
            raise asyncpg.InvalidPasswordError(f'password authentication failed for user "{role}"')
        return conn

    return _connect


async def test_adopt_legacy_owner_role_renames_modulo_to_farna_control() -> None:
    """The exact upgrade path: a legacy-only cluster rejects the canonical
    owner as 28P01 (absent under scram), so the first FAR-2570 boot falls back
    to ``modulo`` and renames it."""
    conn = _RoleConn(canonical_exists=False)
    seen: list[str] = []

    adopted = await adopt_legacy_owner_role(
        host="127.0.0.1",
        port=15432,
        password="pw",
        connect=_scram_connector(conn, seen, present={LEGACY_OWNER_ROLE}),
    )

    assert adopted is True
    assert [urlsplit(dsn).username for dsn in seen] == [OWNER_ROLE, LEGACY_OWNER_ROLE]
    assert conn.executed == [f'ALTER ROLE "{LEGACY_OWNER_ROLE}" RENAME TO "{OWNER_ROLE}"']
    assert conn.closed is True


async def test_adopt_legacy_owner_role_is_a_noop_on_a_fresh_install() -> None:
    """Fresh ``initdb -U farna_control`` cluster: the canonical owner connects
    first, so the legacy role is never probed and nothing is renamed.

    Regression lock for the critical boot failure: probing ``modulo`` first
    raises 28P01 under scram and must NOT be mistaken for a bad credential.
    """
    conn = _RoleConn(canonical_exists=True)
    seen: list[str] = []

    adopted = await adopt_legacy_owner_role(
        host="127.0.0.1",
        port=15432,
        password="pw",
        connect=_scram_connector(conn, seen, present={OWNER_ROLE}),
    )

    assert adopted is False
    assert [urlsplit(dsn).username for dsn in seen] == [OWNER_ROLE]
    assert not conn.executed
    assert conn.closed is True


async def test_adopt_legacy_owner_role_refuses_both_roles_when_only_the_legacy_one_accepts() -> None:
    """Both names exist but only ``modulo`` takes the secrets-file password.

    A rename cannot overwrite a taken name and the canonical role cannot be
    connected as, so the cluster cannot be adopted automatically. Returning
    False here would let the boot die later on a bare authentication error —
    the operator must be told which two roles disagree and how to reconcile.
    """
    conn = _RoleConn(canonical_exists=True)
    seen: list[str] = []

    with pytest.raises(InitdbError, match="BOTH owner roles"):
        await adopt_legacy_owner_role(
            host="127.0.0.1",
            port=15432,
            password="pw",
            connect=_scram_connector(
                conn,
                seen,
                present={OWNER_ROLE, LEGACY_OWNER_ROLE},
                rejected={OWNER_ROLE},
            ),
        )

    assert not conn.executed
    assert conn.closed is True


async def test_adopt_legacy_owner_role_fails_loudly_when_neither_role_accepts_the_password() -> None:
    """Neither name accepts the secrets-file password: never guess."""
    conn = _RoleConn(canonical_exists=False)
    seen: list[str] = []

    with pytest.raises(InitdbError, match="Neither the canonical owner role"):
        await adopt_legacy_owner_role(
            host="127.0.0.1",
            port=15432,
            password="pw",
            connect=_scram_connector(conn, seen, present=set()),
        )

    assert [urlsplit(dsn).username for dsn in seen] == [OWNER_ROLE, LEGACY_OWNER_ROLE]
