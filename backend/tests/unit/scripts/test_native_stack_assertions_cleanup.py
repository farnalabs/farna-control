"""FAR-3494 — ``ns_cleanup_workdir`` must only delete a workdir this run owns.

The shared native-install driver accepts an optional workdir override
(``NATIVE_MATRIX_WORKDIR`` / ``SMOKE_WORKDIR``). Cleanup recursively deletes
that directory because it holds ``config.env`` secrets and the admin database,
so a pre-existing or attacker-controlled path must never be accepted: only a
fresh directory claimed by ``ns_claim_workdir``, carrying this run's ownership
marker, can be removed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.posix_only

REPO_ROOT = Path(__file__).resolve().parents[4]
ASSERTIONS = REPO_ROOT / "scripts" / "native-stack-assertions.sh"


def _run(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None, "bash is required to run the shared native script"
    script = 'set -euo pipefail\nsource "$1"\nNS_LOG_TAG="test"\n' + body
    return subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [bash, "-c", script, "bash", str(ASSERTIONS), str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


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
