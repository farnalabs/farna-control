"""FAR-3179 — the installer runs the OLD upgrade helper inside its own environment.

Nightly run 48901790972 (N-1 leg, ``bundle-v0.4.8`` -> ``bundle-v0.4.9``)
aborted the first native upgrade with::

    WARNING: the installed upgrade helper predates --target-bundle; taking a plain --data-dir dump
      File ".../current/backend/src/farna/launcher/manifest.py", line 77, in <module>
        from cryptography.exceptions import InvalidSignature
    ModuleNotFoundError: No module named 'cryptography'
    ERROR: pre-upgrade pg_dump FAILED (exit 1) - upgrade ABORTED

The installer ran the old bundle's helper with ``PYTHONPATH`` naming only
``<old>/backend/src``. The helper's third-party dependencies live in the OLD
bundle's own environment (``backend/.venv/lib/python*/site-packages`` on
Linux/macOS, ``runtime/python/Lib/site-packages`` on Windows), so the helper
imported ``farna`` but not ``cryptography`` and died before writing anything.

Two halves are pinned here:

* ``scripts/install.sh`` ``run_pre_upgrade_dump`` EXECUTES the helper with the
  old bundle's venv interpreter (when present) and a ``PYTHONPATH`` carrying
  that environment's site-packages. The function is lifted out of the shipped
  script and run against a seeded bundle layout with a recording stub
  interpreter, so the assertion is on the ENVIRONMENT the helper actually
  receives — not on a string in the script.
* ``farna.launcher.manifest`` (in the helper's import chain) no longer imports
  ``cryptography`` at module scope, so importing ``farna.launcher.upgrade``
  succeeds with ``cryptography`` blocked. The verification path still works
  when it IS installed, which is asserted alongside.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from farna.launcher.manifest import ManifestSecurityError, sign_release_bytes, verify_signature

_REPO_ROOT = Path(__file__).resolve().parents[3]
_INSTALL_SH = _REPO_ROOT / "scripts" / "install.sh"
_BACKEND_ROOT = _REPO_ROOT / "backend"
_BACKEND_SRC = _BACKEND_ROOT / "src"

#: The driver EXECUTES the lifted install.sh function under a real POSIX shell.
pytestmark = pytest.mark.posix_only

_FUNCTION_NAME = "run_pre_upgrade_dump"

_DRIVER_PREFIX = """#!/usr/bin/env bash
set -euo pipefail
INSTALL_ROOT="$1"
DATA_DIR="$2"
bundle_dir="$3"
export RECORD="$4"
export SNAPSHOT_DIR="$5"
die() { printf 'DIE: %s\\n' "$*" >&2; exit 1; }
info() { printf 'INFO: %s\\n' "$*"; }
UPGRADE_SNAPSHOT_PATH=""
UPGRADE_SNAPSHOT_NOT_NEEDED=0
"""

_DRIVER_SUFFIX = """
run_pre_upgrade_dump
printf 'SNAPSHOT=%s NOT_NEEDED=%s\\n' "${UPGRADE_SNAPSHOT_PATH}" "${UPGRADE_SNAPSHOT_NOT_NEEDED}"
"""

#: A stub bundled interpreter: records the environment it was handed, declines
#: --target-bundle (empty stdout), and answers the dump with SNAPSHOT_DIR.
_STUB_INTERPRETER = """#!/bin/sh
{
  printf 'interpreter=%s\\n' "$0"
  printf 'pythonpath=%s\\n' "${PYTHONPATH:-}"
  printf 'argv=%s\\n' "$*"
} >> "${RECORD}"
case " $* " in
  *" --help "*) exit 0 ;;
esac
printf '%s\\n' "${SNAPSHOT_DIR}"
"""


def _bash() -> str:
    resolved = shutil.which("bash")
    assert resolved is not None, "the installer is a bash script; bash must be on PATH to test it"
    return resolved


def _function_source(*names: str) -> str:
    """Lift shell function(s) verbatim out of the shipped installer."""
    source = _INSTALL_SH.read_text(encoding="utf-8")
    parts: list[str] = []
    for name in names:
        start = source.index(f"{name}() {{")
        end = source.index("\n}\n", start) + len("\n}\n")
        parts.append(source[start:end])
    return "\n".join(parts)


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _invocations(record: Path) -> list[dict[str, str]]:
    """Parse the stub's per-invocation records into one dict per helper call."""
    calls: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in record.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key == "interpreter" and current:
            calls.append(current)
            current = {}
        current[key] = value
    if current:
        calls.append(current)
    return calls


def _run_pre_upgrade_dump(
    tmp_path: Path,
    *,
    old_root: Path,
    inherited_pythonpath: str,
) -> subprocess.CompletedProcess[str]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    snapshot_dir = tmp_path / "snapshot"
    snapshot_dir.mkdir(exist_ok=True)
    record = tmp_path / "record.txt"
    driver = tmp_path / "driver.sh"
    driver.write_text(
        _DRIVER_PREFIX + _function_source("select_upgrade_helper_module", _FUNCTION_NAME) + _DRIVER_SUFFIX,
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = inherited_pythonpath
    # The function resolves the old bundle as "${INSTALL_ROOT}/current".
    install_root = old_root.parent
    assert old_root == install_root / "current"
    return subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [_bash(), str(driver), str(install_root), str(data_dir), str(old_root), str(record), str(snapshot_dir)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def _seed_bundle(old_root: Path, *, venv: bool) -> dict[str, Path]:
    """Seed the parts of the old bundle layout the function resolves."""
    paths = {
        "helper": old_root / "backend" / "src" / "farna" / "launcher" / "upgrade.py",
        "runtime_python": old_root / "runtime" / "bin" / "python3",
        "runtime_site": old_root / "runtime" / "python" / "Lib" / "site-packages",
        "venv_python": old_root / "backend" / ".venv" / "bin" / "python3",
        "venv_site": old_root / "backend" / ".venv" / "lib" / "python3.12" / "site-packages",
    }
    paths["helper"].parent.mkdir(parents=True, exist_ok=True)
    paths["helper"].write_text("# the old bundle's upgrade helper\n", encoding="utf-8")
    paths["runtime_site"].mkdir(parents=True, exist_ok=True)
    _write_executable(paths["runtime_python"], _STUB_INTERPRETER)
    if venv:
        paths["venv_site"].mkdir(parents=True, exist_ok=True)
        _write_executable(paths["venv_python"], _STUB_INTERPRETER)
    return paths


def test_probe_and_dump_use_the_old_bundles_venv_and_site_packages(tmp_path: Path) -> None:
    """Both helper calls see the venv interpreter with the bundle's site-packages."""
    old_root = tmp_path / "install-root" / "current"
    paths = _seed_bundle(old_root, venv=True)
    inherited = str(tmp_path / "inherited-site-packages")

    result = _run_pre_upgrade_dump(tmp_path, old_root=old_root, inherited_pythonpath=inherited)

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert "SNAPSHOT=" in result.stdout
    calls = _invocations(tmp_path / "record.txt")
    assert len(calls) == 2, calls
    interpreters = {call["interpreter"] for call in calls}
    assert interpreters == {str(paths["venv_python"])}
    pythonpaths = {call["pythonpath"] for call in calls}
    assert len(pythonpaths) == 1, "the capability probe and the dump must share one PYTHONPATH"
    pythonpath = pythonpaths.pop()
    parts = pythonpath.split(os.pathsep)
    assert parts == [
        str(old_root / "backend" / "src"),
        str(paths["venv_site"]),
        str(paths["runtime_site"]),
        inherited,
    ]
    assert "--data-dir" in calls[1]["argv"]
    assert "--target-bundle" not in calls[1]["argv"], "the stub helper predates --target-bundle"


def test_probe_and_dump_fall_back_to_the_bundled_runtime_without_a_venv(tmp_path: Path) -> None:
    """No venv interpreter or venv site-packages: the bundled runtime is used."""
    old_root = tmp_path / "install-root" / "current"
    paths = _seed_bundle(old_root, venv=False)
    inherited = str(tmp_path / "inherited-site-packages")

    result = _run_pre_upgrade_dump(tmp_path, old_root=old_root, inherited_pythonpath=inherited)

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    calls = _invocations(tmp_path / "record.txt")
    assert len(calls) == 2, calls
    interpreters = {call["interpreter"] for call in calls}
    assert interpreters == {str(paths["runtime_python"])}
    pythonpaths = {call["pythonpath"] for call in calls}
    assert len(pythonpaths) == 1, "the capability probe and the dump must share one PYTHONPATH"
    pythonpath = pythonpaths.pop()
    parts = pythonpath.split(os.pathsep)
    assert parts == [
        str(old_root / "backend" / "src"),
        str(paths["runtime_site"]),
        inherited,
    ]
    assert str(old_root / "backend" / ".venv") not in pythonpath


def _run_python(code: str, *, block_cryptography: bool) -> subprocess.CompletedProcess[str]:
    guard = 'import sys\nsys.modules["cryptography"] = None\n' if block_cryptography else ""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = str(_BACKEND_SRC)
    return subprocess.run(  # noqa: S603 - resolved absolute interpreter and test-owned code
        [sys.executable, "-c", guard + code],
        capture_output=True,
        text=True,
        cwd=str(_BACKEND_ROOT),
        env=env,
        timeout=120,
        check=False,
    )


def test_the_cryptography_guard_really_blocks_the_import() -> None:
    """Prove the guard: a blocked import must fail, or the next test proves nothing."""
    result = _run_python("import cryptography\n", block_cryptography=True)
    assert result.returncode != 0, f"the cryptography guard did not block the import:\n{result.stdout}\n{result.stderr}"
    assert "cryptography" in result.stderr


def test_the_upgrade_helper_imports_with_cryptography_blocked() -> None:
    """The helper's import chain must not require cryptography (FAR-3179)."""
    result = _run_python("import farna.launcher.upgrade\nimport farna.launcher.manifest\nprint('IMPORTED')\n", block_cryptography=True)
    assert result.returncode == 0, f"the helper import required cryptography:\n{result.stdout}\n{result.stderr}"
    assert "IMPORTED" in result.stdout


def test_manifest_verification_still_works_when_cryptography_is_installed() -> None:
    """Moving the imports must not change the verification contract."""
    private_key = Ed25519PrivateKey.generate()
    private_hex = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()).hex()
    trust_store = {"test-key": private_key.public_key()}
    payload = b'{"manifest_version": 1}'

    signature = sign_release_bytes(payload, key_id="test-key", private_key_hex=private_hex)

    assert verify_signature(payload, signature, trust_store=trust_store) == "test-key"
    with pytest.raises(ManifestSecurityError):
        verify_signature(payload + b" ", signature, trust_store=trust_store)


# ---------------------------------------------------------------------------
# The --skip-backup acceptance check: shared snapshot verification on a
# STOPPED stack (no live database), inside the old bundle's own environment,
# with errors visible.
# ---------------------------------------------------------------------------

_SKIP_BACKUP_DRIVER_PREFIX = """#!/usr/bin/env bash
set -euo pipefail
INSTALL_ROOT="$1"
DATA_DIR="$2"
die() { printf 'DIE: %s\\n' "$*" >&2; exit 1; }
info() { printf 'INFO: %s\\n' "$*"; }
"""

_SKIP_BACKUP_DRIVER_SUFFIX = """
verify_existing_upgrade_snapshot
"""

_SKIP_BACKUP_DRIVER = _SKIP_BACKUP_DRIVER_PREFIX + _function_source("select_upgrade_helper_module", "verify_existing_upgrade_snapshot") + _SKIP_BACKUP_DRIVER_SUFFIX


def _seed_skip_backup_bundle(old_root: Path, *, pre_rebrand: bool = False) -> dict[str, Path]:
    """Seed the old bundle layout; the helper is the REAL backend source tree."""
    paths = {
        "runtime_python": old_root / "runtime" / "bin" / "python3",
        "runtime_site": old_root / "runtime" / "python" / "Lib" / "site-packages",
        "venv_python": old_root / "backend" / ".venv" / "bin" / "python3",
        "venv_site": old_root / "backend" / ".venv" / "lib" / "python3.12" / "site-packages",
    }
    paths["runtime_site"].mkdir(parents=True, exist_ok=True)
    paths["venv_site"].parent.mkdir(parents=True, exist_ok=True)
    paths["venv_site"].symlink_to(sysconfig.get_paths()["purelib"], target_is_directory=True)
    paths["runtime_python"].parent.mkdir(parents=True, exist_ok=True)
    paths["venv_python"].parent.mkdir(parents=True, exist_ok=True)
    paths["runtime_python"].symlink_to(sys.executable)
    paths["venv_python"].symlink_to(sys.executable)
    src_root = old_root / "backend" / "src"
    if pre_rebrand:
        helper = src_root / ("mod" + "ulo") / "launcher" / "upgrade.py"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text("# the pre-rebrand upgrade helper\n", encoding="utf-8")
    else:
        src_root.parent.mkdir(parents=True, exist_ok=True)
        src_root.symlink_to(_BACKEND_SRC, target_is_directory=True)
    return paths


def _incumbent_heads() -> list[str]:
    from farna.launcher import upgrade as upgrade_module

    heads = upgrade_module._alembic_heads()
    assert heads != ["unknown"], "the test must resolve the real incumbent migration head"
    return heads


def _write_skip_backup_snapshot(
    data_dir: Path,
    name: str,
    *,
    schema_versions: list[str],
    dump_versions: list[str],
) -> Path:
    import hashlib

    snapshot = data_dir / f"pre-upgrade-dump-{name}"
    snapshot.mkdir()
    lines = [
        "--",
        "-- PostgreSQL database dump",
        "--",
        "COPY public.alembic_version (version_num) FROM stdin;",
        *dump_versions,
        "\\.",
        "--",
        "-- PostgreSQL database dump complete",
        "",
    ]
    payload = "\n".join(lines).encode()
    (snapshot / "database.sql").write_bytes(payload)
    checksum = hashlib.sha256(payload).hexdigest()
    manifest = {
        "snapshot_for_upgrade": True,
        "dump_name": "database.sql",
        "dump_bytes": len(payload),
        "dump_sha256": checksum,
    }
    (snapshot / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    restore_manifest = {"file_checksums": {"database.sql": checksum}, "schema_versions": schema_versions}
    (snapshot / "backup-info.json").write_text(json.dumps(restore_manifest), encoding="utf-8")
    return snapshot


def _run_skip_backup_check(
    tmp_path: Path,
    *,
    old_root: Path,
    inherited_pythonpath: str = "",
) -> tuple[subprocess.CompletedProcess[str], Path]:
    driver = tmp_path / "skip_backup_driver.sh"
    driver.write_text(_SKIP_BACKUP_DRIVER, encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = inherited_pythonpath
    data_dir = old_root.parent / "data"
    result = subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [_bash(), str(driver), str(old_root.parent), str(data_dir)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    return result, data_dir


def test_skip_backup_accepts_an_intact_snapshot_on_a_stopped_stack(tmp_path: Path) -> None:
    """The real stopped-stack path (no live database) accepts a verified snapshot."""
    old_root = tmp_path / "install-root" / "current"
    _seed_skip_backup_bundle(old_root)
    data_dir = old_root.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    heads = _incumbent_heads()
    snapshot = _write_skip_backup_snapshot(data_dir, "good", schema_versions=heads, dump_versions=heads)

    result, _data_dir = _run_skip_backup_check(tmp_path, old_root=old_root, inherited_pythonpath=str(tmp_path / "inherited"))

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert result.stdout.strip() == str(snapshot)


def test_skip_backup_refuses_a_snapshot_whose_dump_schema_disagrees(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    _seed_skip_backup_bundle(old_root)
    data_dir = old_root.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    heads = _incumbent_heads()
    _write_skip_backup_snapshot(data_dir, "stale", schema_versions=["head-old"], dump_versions=heads)

    result, _data_dir = _run_skip_backup_check(tmp_path, old_root=old_root)

    assert result.returncode != 0
    assert not result.stdout
    assert "CURRENT schema" in result.stderr
    assert "Traceback" not in result.stderr


def test_skip_backup_refuses_a_stale_but_self_consistent_snapshot(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    _seed_skip_backup_bundle(old_root)
    data_dir = old_root.parent / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    heads = _incumbent_heads()
    stale = ["head-old"]
    assert set(stale) != set(heads)
    _write_skip_backup_snapshot(data_dir, "older", schema_versions=stale, dump_versions=stale)

    result, _data_dir = _run_skip_backup_check(tmp_path, old_root=old_root)

    assert result.returncode != 0
    assert not result.stdout
    assert "CURRENT schema" in result.stderr
    assert "Traceback" not in result.stderr


def test_skip_backup_refuses_when_no_snapshot_exists(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    _seed_skip_backup_bundle(old_root)
    (old_root.parent / "data").mkdir(parents=True, exist_ok=True)

    result, _data_dir = _run_skip_backup_check(tmp_path, old_root=old_root)

    assert result.returncode != 0
    assert not result.stdout
    assert "CURRENT schema" in result.stderr
    assert "Traceback" not in result.stderr


def test_skip_backup_bundle_without_a_helper_dies_cleanly(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    runtime_python = old_root / "runtime" / "bin" / "python3"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.symlink_to(sys.executable)
    (old_root.parent / "data").mkdir(parents=True, exist_ok=True)

    result, _data_dir = _run_skip_backup_check(tmp_path, old_root=old_root)

    assert result.returncode != 0
    assert not result.stdout
    assert "predates the launcher upgrade helper" in result.stderr
    assert "Traceback" not in result.stderr


def test_skip_backup_pre_rebrand_bundle_dies_cleanly(tmp_path: Path) -> None:
    """A pre-rebrand bundle (legacy package path) fails with a clean die, not ImportError."""
    old_root = tmp_path / "install-root" / "current"
    _seed_skip_backup_bundle(old_root, pre_rebrand=True)
    (old_root.parent / "data").mkdir(parents=True, exist_ok=True)

    result, _data_dir = _run_skip_backup_check(tmp_path, old_root=old_root)

    assert result.returncode != 0
    assert not result.stdout
    assert "pre-rebrand" in result.stderr
    assert "ImportError" not in result.stderr
    assert "Traceback" not in result.stderr
