from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from subprocess import Popen

import pytest

pytestmark = pytest.mark.posix_only

REPO_ROOT = Path(__file__).resolve().parents[4]
ASSERTIONS = REPO_ROOT / "scripts" / "native-stack-assertions.sh"


def _run(
    tmp_path: Path,
    body: str,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None, "bash is required to run the shared native script"
    script = 'set -euo pipefail\nsource "$1"\nNS_LOG_TAG="test"\n' + body
    return subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [bash, "-c", script, "bash", str(ASSERTIONS), str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )


def _fake_tool(directory: Path, name: str, *, exit_code: int, marker: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    tool.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{marker}"\nexit {exit_code}\n',
        encoding="utf-8",
    )
    tool.chmod(0o755)


def test_with_timeout_prefers_timeout_then_gtimeout(tmp_path: Path) -> None:
    marker = tmp_path / "argv.txt"
    timeout_bin = tmp_path / "timeout-bin"
    _fake_tool(timeout_bin, "timeout", exit_code=42, marker=str(marker))
    _fake_tool(timeout_bin, "gtimeout", exit_code=43, marker=str(marker))
    result = _run(
        tmp_path,
        'rc=0\nns_with_timeout 7 true || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env={"PATH": str(timeout_bin)},
    )
    assert result.returncode == 0, result.stderr
    assert "rc=42" in result.stdout, "the timeout utility must be preferred when present"
    lines = marker.read_text(encoding="utf-8").splitlines()
    assert lines == ["--kill-after=10", "7", "true"], lines

    marker.unlink()
    gtimeout_bin = tmp_path / "gtimeout-bin"
    _fake_tool(gtimeout_bin, "gtimeout", exit_code=43, marker=str(marker))
    result = _run(
        tmp_path,
        'rc=0\nns_with_timeout 7 true || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env={"PATH": str(gtimeout_bin)},
    )
    assert result.returncode == 0, result.stderr
    assert "rc=43" in result.stdout, "gtimeout must be used when timeout is absent"
    lines = marker.read_text(encoding="utf-8").splitlines()
    assert lines == ["--kill-after=10", "7", "true"], lines


@pytest.mark.skipif(shutil.which("python3") is None, reason="python3 is required for the fallback wrapper")
def test_with_timeout_python_fallback_times_out_and_kills_the_child(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = shutil.which("python3")
    assert python is not None
    (bin_dir / "python3").symlink_to(python)
    pid_file = tmp_path / "child.pid"
    child_code = 'import os, sys, time; open(sys.argv[1], "w").write(str(os.getpid()) + "\\n"); time.sleep(30)'
    body = (
        "start=$SECONDS\n"
        "rc=0\n"
        f'ns_with_timeout 1 "{python}" -c \'{child_code}\' "$2/child.pid" || rc=$?\n'
        "elapsed=$((SECONDS - start))\n"
        'printf "rc=%s elapsed=%s\\n" "$rc" "$elapsed"\n'
        '[ "$rc" -eq 124 ]\n'
        '[ "$elapsed" -le 5 ]\n'
        'IFS= read -r child_pid < "$2/child.pid"\n'
        'if kill -0 "$child_pid" 2>/dev/null; then echo "child survived the timeout" >&2; exit 9; fi\n'
    )
    result = _run(tmp_path, body, env={"PATH": str(bin_dir)})
    assert result.returncode == 0, result.stderr
    assert "rc=124" in result.stdout, result.stdout
    assert pid_file.read_text(encoding="utf-8").strip().isdigit()


@pytest.mark.skipif(shutil.which("python3") is None, reason="python3 is required for the fallback wrapper")
def test_with_timeout_python_fallback_kills_a_grandchild_that_outlives_the_parent(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = shutil.which("python3")
    assert python is not None
    sleep_bin = shutil.which("sleep")
    assert sleep_bin is not None
    (bin_dir / "python3").symlink_to(python)
    (bin_dir / "sleep").symlink_to(sleep_bin)
    child_file = tmp_path / "grandchild.pid"
    child_code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        'gc = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])\n'
        'open(sys.argv[1], "w").write(str(gc.pid) + "\\n")\n'
        "time.sleep(60)\n"
    )
    body = (
        "rc=0\n"
        f'ns_with_timeout 1 "{python}" -c \'{child_code}\' "$2/grandchild.pid" || rc=$?\n'
        'printf "rc=%s\\n" "$rc"\n'
        '[ "$rc" -eq 124 ]\n'
        'IFS= read -r grandchild_pid < "$2/grandchild.pid"\n'
        "for _ in 1 2 3 4 5; do\n"
        '  if ! kill -0 "$grandchild_pid" 2>/dev/null; then exit 0; fi\n'
        "  sleep 1\n"
        "done\n"
        'echo "grandchild survived the timeout" >&2\n'
        "exit 9\n"
    )
    result = _run(tmp_path, body, env={"PATH": str(bin_dir)})
    assert result.returncode == 0, result.stderr
    assert "rc=124" in result.stdout, result.stdout
    assert child_file.read_text(encoding="utf-8").strip().isdigit()


@pytest.mark.skipif(shutil.which("python3") is None, reason="python3 is required for the fallback wrapper")
def test_with_timeout_python_fallback_preserves_the_callers_stdin(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = shutil.which("python3")
    assert python is not None
    (bin_dir / "python3").symlink_to(python)
    result = _run(
        tmp_path,
        "printf \"hello-through-stdin\\n\" | ns_with_timeout 10 python3 -c 'import sys; sys.stdout.write(sys.stdin.read())'\n",
        env={"PATH": str(bin_dir)},
    )
    assert result.returncode == 0, result.stderr
    assert "hello-through-stdin" in result.stdout, result.stdout


def test_with_timeout_fails_closed_when_no_mechanism_exists(tmp_path: Path) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run(
        tmp_path,
        'rc=0\nns_with_timeout 5 true || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env={"PATH": str(empty)},
    )
    assert result.returncode == 0, result.stderr
    assert "rc=127" in result.stdout, result.stdout
    assert "ERROR" in result.stderr
    assert "no timeout mechanism" in result.stderr


@pytest.fixture
def spawn_sleep() -> Iterator[Callable[[], Popen[bytes]]]:
    processes: list[Popen[bytes]] = []

    def _spawn() -> Popen[bytes]:
        sleep_bin = shutil.which("sleep")
        assert sleep_bin is not None, "sleep is required for this test"
        proc = Popen([sleep_bin, "300"], start_new_session=True)  # noqa: S603 - resolved sleep executable owned by this test
        processes.append(proc)
        return proc

    yield _spawn
    for proc in processes:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _fake_users_cli(tmp_path: Path, *, exact_exit: int | None = None) -> Path:
    fake_cli = tmp_path / "fake-cli"
    if exact_exit is not None:
        fake_cli.write_text(f"#!/bin/sh\nexit {exact_exit}\n", encoding="utf-8")
        fake_cli.chmod(0o755)
        return fake_cli
    impl = tmp_path / "fake_users_add.py"
    impl.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "import click\n"
        "args = sys.argv[1:]\n"
        "email = args[2]\n"
        "password = click.prompt('Password', hide_input=True, confirmation_prompt=True)\n"
        "if password != 'Str0ng!Passw0rd':\n"
        "    print('unexpected password', file=sys.stderr)\n"
        "    raise SystemExit(4)\n"
        "Path(__file__).with_name('created.txt').write_text(f'created {email} admin', encoding='utf-8')\n"
        "print(f'created {email} admin')\n",
        encoding="utf-8",
    )
    fake_cli.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{impl}" "$@"\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    return fake_cli


@pytest.mark.skipif(shutil.which("python3") is None, reason="python3 is required for the pty password driver")
def test_users_add_with_password_answers_the_hidden_double_prompt(tmp_path: Path) -> None:
    _fake_users_cli(tmp_path)
    result = _run(
        tmp_path,
        'ns_users_add_with_password "$2/fake-cli" "admin@example.test" "Str0ng!Passw0rd" 30\n',
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "created admin@example.test admin"


@pytest.mark.skipif(shutil.which("python3") is None, reason="python3 is required for the pty password driver")
def test_users_add_with_password_propagates_the_cli_exit_code(tmp_path: Path) -> None:
    _fake_users_cli(tmp_path, exact_exit=7)
    result = _run(
        tmp_path,
        'rc=0\nns_users_add_with_password "$2/fake-cli" "admin@example.test" "Str0ng!Passw0rd" 30 > "$2/out" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert "rc=7" in result.stdout, result.stdout


def _fake_docker(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "containers.txt"
    fake = bin_dir / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        'state="${FAKE_DOCKER_STATE}"\n'
        'if [ "$1" = "ps" ]; then\n'
        '  if [ "${FAKE_DOCKER_LIST_FAIL:-0}" = "1" ]; then exit 1; fi\n'
        '  for arg in "$@"; do\n'
        '    case "$arg" in\n'
        "      label=farna-control.run.id=*)\n"
        '        want="${arg#label=farna-control.run.id=}"\n'
        "        while read -r cid rid; do\n"
        '          [ "$rid" = "$want" ] && printf "%s\\n" "$cid"\n'
        '        done < "${state}"\n'
        "        exit 0 ;;\n"
        "    esac\n"
        "  done\n"
        "  exit 1\n"
        "fi\n"
        'if [ "$1" = "rm" ]; then\n'
        "  shift\n"
        '  [ "$1" = "-f" ] && shift\n'
        '  for id in "$@"; do\n'
        '    if [ -n "${FAKE_DOCKER_KEEP:-}" ] && [ "${id}" = "${FAKE_DOCKER_KEEP}" ]; then continue; fi\n'
        '    grep -v "^${id} " "${state}" > "${state}.next" || true\n'
        '    mv "${state}.next" "${state}"\n'
        "  done\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bin_dir, state


def _docker_env(bin_dir: Path, state: Path, *, keep: str = "", list_fail: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_DOCKER_STATE"] = str(state)
    env["FAKE_DOCKER_LIST_FAIL"] = "1" if list_fail else "0"
    if keep:
        env["FAKE_DOCKER_KEEP"] = keep
    return env


_OUR_RUN = "11111111-1111-4111-8111-111111111111"
_OTHER_RUN = "22222222-2222-4222-8222-222222222222"


def test_remove_labelled_containers_removes_only_recorded_run_ids(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text(f"ours-1 {_OUR_RUN}\nother-1 {_OTHER_RUN}\nours-2 {_OUR_RUN}\n", encoding="utf-8")
    (tmp_path / "run-ids").write_text(f"{_OUR_RUN}\n", encoding="utf-8")
    result = _run(tmp_path, 'ns_remove_labelled_containers "$2/run-ids"\n', env=_docker_env(bin_dir, state))
    assert result.returncode == 0, result.stderr
    assert state.read_text(encoding="utf-8") == f"other-1 {_OTHER_RUN}\n"


def test_remove_labelled_containers_removes_every_recorded_run(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text(f"ours-1 {_OUR_RUN}\nother-1 {_OTHER_RUN}\n", encoding="utf-8")
    (tmp_path / "run-ids").write_text(f"{_OUR_RUN}\n{_OTHER_RUN}\n", encoding="utf-8")
    result = _run(tmp_path, 'ns_remove_labelled_containers "$2/run-ids"\n', env=_docker_env(bin_dir, state))
    assert result.returncode == 0, result.stderr
    assert not state.read_text(encoding="utf-8")


def test_remove_labelled_containers_reports_when_a_recorded_container_remains(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text(f"stuck-1 {_OUR_RUN}\n", encoding="utf-8")
    (tmp_path / "run-ids").write_text(f"{_OUR_RUN}\n", encoding="utf-8")
    result = _run(
        tmp_path,
        'rc=0\nns_remove_labelled_containers "$2/run-ids" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=_docker_env(bin_dir, state, keep="stuck-1"),
    )
    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, result.stdout
    assert state.read_text(encoding="utf-8") == f"stuck-1 {_OUR_RUN}\n"


def test_remove_labelled_containers_without_a_run_ids_file_removes_nothing(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text(f"ours-1 {_OUR_RUN}\n", encoding="utf-8")
    result = _run(tmp_path, 'ns_remove_labelled_containers "$2/missing-ids"\n', env=_docker_env(bin_dir, state))
    assert result.returncode == 0, result.stderr
    assert state.read_text(encoding="utf-8") == f"ours-1 {_OUR_RUN}\n"


def test_remove_labelled_containers_fails_on_a_malformed_recorded_run_id(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text("", encoding="utf-8")
    (tmp_path / "run-ids").write_text(f"{'-' * 36}\n", encoding="utf-8")
    result = _run(
        tmp_path,
        'rc=0\nns_remove_labelled_containers "$2/run-ids" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=_docker_env(bin_dir, state),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout


def test_remove_labelled_containers_fails_when_the_docker_listing_fails(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text(f"ours-1 {_OUR_RUN}\n", encoding="utf-8")
    (tmp_path / "run-ids").write_text(f"{_OUR_RUN}\n", encoding="utf-8")
    result = _run(
        tmp_path,
        'rc=0\nns_remove_labelled_containers "$2/run-ids" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=_docker_env(bin_dir, state, list_fail=True),
    )
    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, result.stdout
    assert state.read_text(encoding="utf-8") == f"ours-1 {_OUR_RUN}\n"


def test_cleanup_refuses_an_unclaimed_existing_directory(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("keep\n", encoding="utf-8")

    result = _run(
        tmp_path,
        'rc=0\nns_cleanup_workdir "$2/victim" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\ntest -f "$2/victim/keep"\n',
    )

    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, result.stdout
    assert "refusing cleanup of unclaimed workdir" in (tmp_path / "err").read_text(encoding="utf-8")
    assert (victim / "keep").is_file()


def test_claim_refuses_pre_existing_path_and_symlink(tmp_path: Path) -> None:
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "keep").write_text("keep\n", encoding="utf-8")
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)

    result = _run(
        tmp_path,
        'if ns_claim_workdir "$2/existing" >"$2/out" 2>"$2/err"; then exit 9; fi\n'
        'grep -q "refusing pre-existing workdir" "$2/err"\n'
        'test ! -e "$2/existing/.ns-workdir-owner"\n'
        'if ns_claim_workdir "$2/link" >"$2/out2" 2>"$2/err2"; then exit 9; fi\n'
        'grep -q "refusing pre-existing workdir" "$2/err2"\n'
        'test -d "$2/target"\n',
    )

    assert result.returncode == 0, result.stderr
    assert (existing / "keep").is_file()


def test_claim_then_cleanup_removes_the_fresh_workdir(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        'ns_claim_workdir\nwd="${NS_CLAIMED_WORKDIR}"\ntest -d "$wd"\ntest -f "$wd/.ns-workdir-owner"\ntouch "$wd/secret"\nns_cleanup_workdir "$wd"\ntest ! -e "$wd"\n',
    )

    assert result.returncode == 0, result.stderr


def test_claim_then_cleanup_accepts_an_ownership_marker_without_a_trailing_newline(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        'ns_claim_workdir\nwd="${NS_CLAIMED_WORKDIR}"\ntoken="$(cat "$wd/.ns-workdir-owner")"\nprintf "%s" "$token" > "$wd/.ns-workdir-owner"\nns_cleanup_workdir "$wd"\ntest ! -e "$wd"\n',
    )

    assert result.returncode == 0, result.stderr


def test_cleanup_refuses_when_ownership_marker_is_tampered(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        'ns_claim_workdir "$2/fresh"\nwd="${NS_CLAIMED_WORKDIR}"\ntouch "$wd/keep"\nprintf "bogus\\n" > "$wd/.ns-workdir-owner"\nrc=0\nns_cleanup_workdir "$wd" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\ntest -f "$wd/keep"\ngrep -q "ownership marker does not match" "$2/err"\n',
    )

    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, result.stdout
    assert (tmp_path / "fresh" / "keep").is_file()


def test_scrub_install_env_unsets_the_canonical_overrides(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        "export FARNA_CONTROL_INSTALL_ROOT=/x FARNA_CONTROL_BIN_DIR=/x FARNA_CONTROL_DATA_DIR=/x "
        "FARNA_CONTROL_MAX_LOCAL_CONCURRENCY=9 RUNNER_CAPACITY_GATE_ENABLED=1 XDG_DATA_HOME=/x\n"
        "ns_scrub_install_env\n"
        "for name in FARNA_CONTROL_INSTALL_ROOT FARNA_CONTROL_BIN_DIR FARNA_CONTROL_DATA_DIR "
        "FARNA_CONTROL_MAX_LOCAL_CONCURRENCY RUNNER_CAPACITY_GATE_ENABLED XDG_DATA_HOME; do\n"
        '  if [ -n "${!name:-}" ]; then echo "still set: ${name}" >&2; exit 9; fi\n'
        "done\n",
    )

    assert result.returncode == 0, result.stderr


def test_cleanup_refuses_a_path_other_than_the_claimed_workdir(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        'ns_claim_workdir "$2/fresh"\nwd="${NS_CLAIMED_WORKDIR}"\nmkdir "$2/other"\ntouch "$2/other/keep"\n'
        'rc=0\nns_cleanup_workdir "$2/other" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n'
        'test -f "$2/other/keep"\ngrep -q "refusing cleanup of unclaimed workdir" "$2/err"\n'
        'ns_cleanup_workdir "$wd"\ntest ! -e "$wd"\n',
    )

    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, result.stdout
    assert (tmp_path / "other" / "keep").is_file()


def _fake_sleep_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "fastbin"
    bin_dir.mkdir(exist_ok=True)
    fake_sleep = bin_dir / "sleep"
    fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sleep.chmod(0o755)
    return bin_dir


def _spawn_parent_with_child(tmp_path: Path) -> tuple[Popen[bytes], int]:
    sleep_bin = shutil.which("sleep")
    assert sleep_bin is not None, "sleep is required for this test"
    child_file = tmp_path / "child.pid"
    parent_code = f"import subprocess, sys, time\nchild = subprocess.Popen([{sleep_bin!r}, '300'])\nopen(sys.argv[1], 'w').write(str(child.pid) + '\\n')\ntime.sleep(300)\n"
    parent = Popen([sys.executable, "-c", parent_code, str(child_file)], start_new_session=True)  # noqa: S603 - test-owned interpreter and script
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if child_file.is_file():
            text = child_file.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return parent, int(text)
        if parent.poll() is not None:
            break
        time.sleep(0.05)
    raise AssertionError("the test parent did not publish its child pid")


def _launcher_data_dir(tmp_path: Path, pid: int, *, ticks: int | None = None) -> Path:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    actual = int(raw.rpartition(")")[2].split()[19])
    (tmp_path / "data.lock").write_text(
        json.dumps({"pid": pid, "mode": "serve", "starttime": actual if ticks is None else ticks}),
        encoding="utf-8",
    )
    return data


def _fake_cli(tmp_path: Path, *, status_line: str, stop_exit: int) -> Path:
    cli = tmp_path / "fake-cli"
    cli.write_text(
        f'#!/bin/sh\nif [ "$1" = "status" ]; then\n  {status_line}\n  exit 0\nfi\nexit {stop_exit}\n',
        encoding="utf-8",
    )
    cli.chmod(0o755)
    return cli


def test_stop_stack_fails_when_status_json_is_unparseable(tmp_path: Path) -> None:
    _fake_cli(tmp_path, status_line="printf 'not-json\\n'", stop_exit=0)
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() != "rc=0", result.stdout
    assert "could not be parsed" in (tmp_path / "err").read_text(encoding="utf-8")


def test_stop_stack_fails_when_status_is_unavailable(tmp_path: Path) -> None:
    _fake_cli(tmp_path, status_line="exit 1", stop_exit=0)
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "cannot verify recorded stack processes" in (tmp_path / "err").read_text(encoding="utf-8")


def test_stop_stack_terminates_a_recorded_process_when_stop_fails(tmp_path: Path) -> None:
    sleep_bin = shutil.which("sleep")
    assert sleep_bin is not None, "sleep is required for this test"
    recorded = Popen([sleep_bin, "300"], start_new_session=True)  # noqa: S603 - resolved sleep executable owned by this test
    untouched = Popen([sleep_bin, "300"], start_new_session=True)  # noqa: S603 - resolved sleep executable owned by this test
    try:
        fastbin = tmp_path / "fastbin"
        fastbin.mkdir()
        fake_sleep = fastbin / "sleep"
        fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_sleep.chmod(0o755)
        data_dir = _launcher_data_dir(tmp_path, recorded.pid)
        _fake_cli(
            tmp_path,
            status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {recorded.pid}}}, "components": {{}}}}\\n\'',
            stop_exit=1,
        )
        env = dict(os.environ)
        env["PATH"] = f"{fastbin}{os.pathsep}{env.get('PATH', '')}"
        result = _run(
            tmp_path,
            'rc=0\nns_stop_stack "$2/fake-cli" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() != "rc=0", result.stdout
        assert recorded.wait(timeout=10) is not None
        assert untouched.poll() is None, "an unrelated process was signalled"
    finally:
        for proc in (recorded, untouched):
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_stop_stack_fails_when_a_recorded_process_survives_stop(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ps = bin_dir / "ps"
    fake_ps.write_text(
        '#!/bin/sh\nif [ "$1" = "-p" ]; then printf "fake-stack-process\\n"; exit 0; fi\nif [ "$1" = "-A" ]; then printf "%s 1\\n" "${FAKE_PS_PID}"; exit 0; fi\nexit 0\n',
        encoding="utf-8",
    )
    fake_ps.chmod(0o755)
    fake_sleep = bin_dir / "sleep"
    fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sleep.chmod(0o755)
    sleeper = spawn_sleep()
    data_dir = _launcher_data_dir(tmp_path, sleeper.pid)
    _fake_cli(
        tmp_path,
        status_line='printf \'{"data_dir": "%s", "launcher": {"pid": %s}, "components": {}}\\n\' "${FAKE_DATA_DIR}" "${FAKE_PS_PID}"',
        stop_exit=0,
    )
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_PS_PID"] = str(sleeper.pid)
    env["FAKE_DATA_DIR"] = str(data_dir)
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "survived SIGKILL verification" in (tmp_path / "err").read_text(encoding="utf-8")


def test_stop_stack_fails_when_status_reports_no_pids(tmp_path: Path) -> None:
    _fake_cli(tmp_path, status_line="printf '{\"components\": {}}\\n'", stop_exit=0)
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "reported no stack PIDs" in (tmp_path / "err").read_text(encoding="utf-8")


def test_stop_stack_fails_when_ps_cannot_inspect_a_live_recorded_process(tmp_path: Path) -> None:
    sleep_bin = shutil.which("sleep")
    assert sleep_bin is not None, "sleep is required for this test"
    ps_bin = shutil.which("ps")
    assert ps_bin is not None, "ps is required for this test"
    recorded = Popen([sleep_bin, "300"], start_new_session=True)  # noqa: S603 - resolved sleep executable owned by this test
    try:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_ps = bin_dir / "ps"
        fake_ps.write_text(
            f'#!/bin/sh\nif [ "$1" = "-p" ]; then exit 1; fi\nexec "{ps_bin}" "$@"\n',
            encoding="utf-8",
        )
        fake_ps.chmod(0o755)
        fake_sleep = bin_dir / "sleep"
        fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_sleep.chmod(0o755)
        data_dir = _launcher_data_dir(tmp_path, recorded.pid)
        _fake_cli(
            tmp_path,
            status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {recorded.pid}}}, "components": {{}}}}\\n\'',
            stop_exit=0,
        )
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        result = _run(
            tmp_path,
            'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "rc=1", result.stdout
        assert "could not inspect recorded stack process" in (tmp_path / "err").read_text(encoding="utf-8")
    finally:
        if recorded.poll() is None:
            recorded.kill()
            recorded.wait()


def test_stop_stack_fails_when_process_inspection_fails(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ps = bin_dir / "ps"
    fake_ps.write_text(
        '#!/bin/sh\nif [ "$1" = "-p" ]; then exit 2; fi\nif [ "$1" = "-A" ]; then printf "%s 1\\n" "${FAKE_PS_PID}"; exit 0; fi\nexit 0\n',
        encoding="utf-8",
    )
    fake_ps.chmod(0o755)
    fake_sleep = bin_dir / "sleep"
    fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sleep.chmod(0o755)
    sleeper = spawn_sleep()
    data_dir = _launcher_data_dir(tmp_path, sleeper.pid)
    _fake_cli(
        tmp_path,
        status_line='printf \'{"data_dir": "%s", "launcher": {"pid": %s}, "components": {}}\\n\' "${FAKE_DATA_DIR}" "${FAKE_PS_PID}"',
        stop_exit=0,
    )
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_PS_PID"] = str(sleeper.pid)
    env["FAKE_DATA_DIR"] = str(data_dir)
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "could not inspect recorded stack process" in (tmp_path / "err").read_text(encoding="utf-8")


def test_stop_stack_fails_when_descendant_enumeration_fails(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ps = bin_dir / "ps"
    fake_ps.write_text(
        '#!/bin/sh\nif [ "$1" = "-p" ]; then printf "fake-stack-process\\n"; exit 0; fi\nif [ "$1" = "-A" ]; then exit 2; fi\nexit 0\n',
        encoding="utf-8",
    )
    fake_ps.chmod(0o755)
    fake_sleep = bin_dir / "sleep"
    fake_sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sleep.chmod(0o755)
    sleeper = spawn_sleep()
    data_dir = _launcher_data_dir(tmp_path, sleeper.pid)
    _fake_cli(
        tmp_path,
        status_line='printf \'{"data_dir": "%s", "launcher": {"pid": %s}, "components": {}}\\n\' "${FAKE_DATA_DIR}" "${FAKE_PS_PID}"',
        stop_exit=0,
    )
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_PS_PID"] = str(sleeper.pid)
    env["FAKE_DATA_DIR"] = str(data_dir)
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "could not enumerate descendant stack processes" in (tmp_path / "err").read_text(encoding="utf-8")


def test_stop_stack_refuses_a_recycled_launcher_pid_without_signalling(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    sleeper = spawn_sleep()
    data_dir = _launcher_data_dir(tmp_path, sleeper.pid)
    raw = Path(f"/proc/{sleeper.pid}/stat").read_text(encoding="ascii")
    actual = int(raw.rpartition(")")[2].split()[19])
    _launcher_data_dir(tmp_path, sleeper.pid, ticks=actual + 1)
    _fake_cli(
        tmp_path,
        status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {sleeper.pid}}}, "components": {{}}}}\\n\'',
        stop_exit=0,
    )
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "launcher identity could not be verified" in (tmp_path / "err").read_text(encoding="utf-8")
    assert sleeper.poll() is None, "a process with a recycled launcher pid was signalled"


def test_stop_stack_refuses_when_the_launcher_lock_is_missing(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    sleeper = spawn_sleep()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _fake_cli(
        tmp_path,
        status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {sleeper.pid}}}, "components": {{}}}}\\n\'',
        stop_exit=0,
    )
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "launcher identity could not be verified" in (tmp_path / "err").read_text(encoding="utf-8")
    assert sleeper.poll() is None, "a process without a verifiable launcher lock was signalled"


def test_stop_stack_refuses_when_the_launcher_lock_names_another_pid(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    sleeper = spawn_sleep()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    raw = Path(f"/proc/{sleeper.pid}/stat").read_text(encoding="ascii")
    ticks = int(raw.rpartition(")")[2].split()[19])
    (tmp_path / "data.lock").write_text(
        json.dumps({"pid": sleeper.pid + 1, "mode": "serve", "starttime": ticks}),
        encoding="utf-8",
    )
    _fake_cli(
        tmp_path,
        status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {sleeper.pid}}}, "components": {{}}}}\\n\'',
        stop_exit=0,
    )
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "launcher identity could not be verified" in (tmp_path / "err").read_text(encoding="utf-8")
    assert sleeper.poll() is None, "a process whose launcher lock names another pid was signalled"


def test_stop_stack_refuses_a_recorded_component_that_is_not_a_child_of_the_launcher(tmp_path: Path, spawn_sleep: Callable[[], Popen[bytes]]) -> None:
    launcher = spawn_sleep()
    foreign = spawn_sleep()
    data_dir = _launcher_data_dir(tmp_path, launcher.pid)
    bin_dir = _fake_sleep_bin(tmp_path)
    _fake_cli(
        tmp_path,
        status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {launcher.pid}}}, "components": {{"postgres": {{"pid": {foreign.pid}}}}}}}\\n\'',
        stop_exit=0,
    )
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    result = _run(
        tmp_path,
        'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=1", result.stdout
    assert "is not a child of launcher" in (tmp_path / "err").read_text(encoding="utf-8")
    assert foreign.poll() is None, "a recorded component that is not a child of the launcher was signalled"


def test_stop_stack_verifies_and_stops_a_recorded_child_of_the_launcher(tmp_path: Path) -> None:
    parent, child_pid = _spawn_parent_with_child(tmp_path)
    try:
        data_dir = _launcher_data_dir(tmp_path, parent.pid)
        bin_dir = _fake_sleep_bin(tmp_path)
        _fake_cli(
            tmp_path,
            status_line=f'printf \'{{"data_dir": "{data_dir.as_posix()}", "launcher": {{"pid": {parent.pid}}}, "components": {{"postgres": {{"pid": {child_pid}}}}}}}\\n\'',
            stop_exit=0,
        )
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        result = _run(
            tmp_path,
            'rc=0\nns_stop_stack "$2/fake-cli" 2>"$2/err" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "rc=0", result.stdout
        assert parent.wait(timeout=10) is not None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("a verified child of the launcher survived the stop")
    finally:
        for proc in (parent,):
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        with contextlib.suppress(ProcessLookupError):
            os.kill(child_pid, 9)


def _extract_shell_function(script: Path, name: str) -> str:
    lines = script.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"{name}() {{")
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start : end + 1])


@pytest.mark.parametrize(
    ("script_name", "stub_env_names"),
    [
        (
            "native-runner-matrix.sh",
            {
                "ns_stop_stack": "STUB_STOP_FAIL",
                "ns_remove_labelled_containers": "STUB_REMOVE_FAIL",
                "ns_cleanup_workdir": "STUB_CLEANUP_FAIL",
            },
        ),
        (
            "native-firstrun-smoke.sh",
            {"ns_stop_stack": "STUB_STOP_FAIL", "ns_cleanup_workdir": "STUB_CLEANUP_FAIL"},
        ),
    ],
)
def test_cleanup_promotes_helper_failures_to_nonzero(tmp_path: Path, script_name: str, stub_env_names: dict[str, str]) -> None:
    cleanup = _extract_shell_function(REPO_ROOT / "scripts" / "linux" / script_name, "cleanup")
    calls_file = tmp_path / "calls"
    stubs = "\n".join(f'{name}() {{ printf "%s\\n" "{name}" >> "{calls_file.as_posix()}"; return "${{{env_name}:-0}}"; }}' for name, env_name in stub_env_names.items())
    for failing in (None, *stub_env_names):
        calls_file.unlink(missing_ok=True)
        env = dict(os.environ)
        for name, env_name in stub_env_names.items():
            env[env_name] = "1" if name == failing else "0"
        body = cleanup + '\nCLI=/bin/true\nWORKDIR="$2"\nRUN_IDS_FILE="$2/ids"\nSTARTED=1\n' + "NATIVE_MATRIX_KEEP_RUNNING=0\nSMOKE_KEEP_RUNNING=0\nADMIN_PASSWORD=dummy\n" + stubs + "\ntrap 'cleanup' EXIT\nexit 0\n"
        result = _run(tmp_path, body, env=env)
        expected = 0 if failing is None else 1
        assert result.returncode == expected, f"{script_name} failing={failing}: {result.stdout}{result.stderr}"
        calls = calls_file.read_text(encoding="utf-8").splitlines() if calls_file.is_file() else []
        if failing == "ns_stop_stack":
            assert "ns_cleanup_workdir" not in calls, f"{script_name} removed the workdir after stop verification failed: {calls}"
        else:
            assert "ns_cleanup_workdir" in calls, f"{script_name} did not clean the workdir: {calls}"


def test_native_runner_matrix_requires_preconditions_when_required() -> None:
    backend = REPO_ROOT / "backend"
    base_env = {key: value for key, value in os.environ.items() if not key.startswith("FARNA_NATIVE_MATRIX_")}
    args = [
        sys.executable,
        "-m",
        "pytest",
        "tests/native/test_native_runner_matrix.py",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    required = dict(base_env, FARNA_NATIVE_MATRIX_REQUIRED="1")
    failed = subprocess.run(args, cwd=backend, env=required, capture_output=True, text=True, timeout=120, check=False)  # noqa: S603 - test-owned interpreter and repo test path
    assert failed.returncode not in (0, 5), failed.stdout + failed.stderr
    assert "NativeMatrixError" in failed.stdout + failed.stderr
    skipped = subprocess.run(args, cwd=backend, env=base_env, capture_output=True, text=True, timeout=120, check=False)  # noqa: S603 - test-owned interpreter and repo test path
    assert skipped.returncode == 5, skipped.stdout + skipped.stderr
