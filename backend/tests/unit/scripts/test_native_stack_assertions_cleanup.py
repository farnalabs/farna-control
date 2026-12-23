"""FAR-3494 — ``ns_cleanup_workdir`` must only delete a workdir this run owns.

The shared native-install driver accepts an optional workdir override
(``NATIVE_MATRIX_WORKDIR`` / ``SMOKE_WORKDIR``). Cleanup recursively deletes
that directory because it holds ``config.env`` secrets and the admin database,
so a pre-existing or attacker-controlled path must never be accepted: only a
fresh directory claimed by ``ns_claim_workdir``, carrying this run's ownership
marker, can be removed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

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
    """Install an executable fake command that records its argv and exits."""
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


def _fake_users_cli(tmp_path: Path, *, exact_exit: int | None = None) -> Path:
    """Write a fake ``farna-control`` CLI for the pty password driver tests."""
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
        'if [ "$1" = "ps" ]; then cat "${state}"; exit 0; fi\n'
        'if [ "$1" = "rm" ]; then\n'
        "  shift\n"
        '  [ "$1" = "-f" ] && shift\n'
        '  for id in "$@"; do\n'
        '    if [ -n "${FAKE_DOCKER_KEEP:-}" ] && [ "${id}" = "${FAKE_DOCKER_KEEP}" ]; then continue; fi\n'
        '    grep -v "^${id}$" "${state}" > "${state}.next" || true\n'
        '    mv "${state}.next" "${state}"\n'
        "  done\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bin_dir, state


def _docker_env(bin_dir: Path, state: Path, *, keep: str = "") -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_DOCKER_STATE"] = str(state)
    if keep:
        env["FAKE_DOCKER_KEEP"] = keep
    return env


def test_remove_labelled_containers_preserves_baseline_and_removes_new(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text("baseline\nnew\n", encoding="utf-8")
    result = _run(tmp_path, 'ns_remove_labelled_containers "baseline"\n', env=_docker_env(bin_dir, state))
    assert result.returncode == 0, result.stderr
    assert state.read_text(encoding="utf-8") == "baseline\n"


def test_remove_labelled_containers_reports_when_new_container_remains(tmp_path: Path) -> None:
    bin_dir, state = _fake_docker(tmp_path)
    state.write_text("baseline\nstuck\n", encoding="utf-8")
    result = _run(
        tmp_path,
        'rc=0\nns_remove_labelled_containers "baseline" || rc=$?\nprintf "rc=%s\\n" "$rc"\n',
        env=_docker_env(bin_dir, state, keep="stuck"),
    )
    assert result.returncode == 0, result.stderr
    assert "rc=1" in result.stdout, result.stdout
    assert state.read_text(encoding="utf-8") == "baseline\nstuck\n"


def test_cleanup_refuses_an_unclaimed_existing_directory(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("keep\n", encoding="utf-8")

    result = _run(
        tmp_path,
        'ns_cleanup_workdir "$2/victim"\ntest -f "$2/victim/keep"\n',
    )

    assert result.returncode == 0, result.stderr
    assert "refusing cleanup of unclaimed workdir" in result.stderr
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


def test_cleanup_refuses_when_ownership_marker_is_tampered(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        'ns_claim_workdir "$2/fresh"\nwd="${NS_CLAIMED_WORKDIR}"\ntouch "$wd/keep"\nprintf "bogus\\n" > "$wd/.ns-workdir-owner"\nns_cleanup_workdir "$wd" 2>"$2/err"\ntest -f "$wd/keep"\ngrep -q "ownership marker does not match" "$2/err"\n',
    )

    assert result.returncode == 0, result.stderr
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
        'ns_claim_workdir "$2/fresh"\nwd="${NS_CLAIMED_WORKDIR}"\nmkdir "$2/other"\ntouch "$2/other/keep"\nns_cleanup_workdir "$2/other" 2>"$2/err"\ntest -f "$2/other/keep"\ngrep -q "refusing cleanup of unclaimed workdir" "$2/err"\nns_cleanup_workdir "$wd"\ntest ! -e "$wd"\n',
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "other" / "keep").is_file()
