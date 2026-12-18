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

import hashlib
import json
import os
import shutil
import subprocess
import sys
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


def _function_source(name: str) -> str:
    """Lift one shell function verbatim out of the shipped installer."""
    source = _INSTALL_SH.read_text(encoding="utf-8")
    start = source.index(f"{name}() {{")
    end = source.index("\n}\n", start) + len("\n}\n")
    return source[start:end]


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
    driver.write_text(_DRIVER_PREFIX + _function_source(_FUNCTION_NAME) + _DRIVER_SUFFIX, encoding="utf-8")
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
# The --skip-backup acceptance check: shared snapshot verification against the
# INCUMBENT migration-tree heads (no live DB on the stopped-stack second pass),
# inside the old bundle's own environment, with errors visible.
# ---------------------------------------------------------------------------

_SKIP_BACKUP_DRIVER_PREFIX = """#!/usr/bin/env bash
set -euo pipefail
INSTALL_ROOT="$1"
DATA_DIR="$2"
die() { printf 'DIE: %s\\n' "$*" >&2; exit 1; }
"""

_SKIP_BACKUP_DRIVER_SUFFIX = """
verify_existing_upgrade_snapshot
"""

_FAKE_UPGRADE_MODULE = """import json
import os
from pathlib import Path


def live_database_revisions(data_dir):
    raise AssertionError("the stopped-stack --skip-backup check must not query Postgres")


def _alembic_heads():
    return ["head-incumbent"]


def _require_existing_snapshot(data_dir, *, current_heads=None):
    if os.environ.get("REJECT"):
        raise RuntimeError("snapshot-of-stale-schema")
    Path(os.environ["RECORD"]).write_text(
        json.dumps(
            {
                "data_dir": str(data_dir),
                "current_heads": current_heads,
                "pythonpath": os.environ.get("PYTHONPATH", ""),
            }
        ),
        encoding="utf-8",
    )
    return Path(data_dir) / "pre-upgrade-dump-good"
"""


def _seed_skip_backup_bundle(old_root: Path) -> dict[str, Path]:
    paths = {
        "runtime_python": old_root / "runtime" / "bin" / "python3",
        "runtime_site": old_root / "runtime" / "python" / "Lib" / "site-packages",
        "venv_python": old_root / "backend" / ".venv" / "bin" / "python3",
        "venv_site": old_root / "backend" / ".venv" / "lib" / "python3.12" / "site-packages",
        "upgrade": old_root / "backend" / "src" / "farna" / "launcher" / "upgrade.py",
    }
    paths["runtime_site"].mkdir(parents=True, exist_ok=True)
    paths["venv_site"].mkdir(parents=True, exist_ok=True)
    paths["runtime_python"].parent.mkdir(parents=True, exist_ok=True)
    paths["venv_python"].parent.mkdir(parents=True, exist_ok=True)
    paths["runtime_python"].symlink_to(sys.executable)
    paths["venv_python"].symlink_to(sys.executable)
    paths["upgrade"].parent.mkdir(parents=True, exist_ok=True)
    (paths["upgrade"].parents[1] / "__init__.py").write_text("", encoding="utf-8")
    (paths["upgrade"].parent / "__init__.py").write_text("", encoding="utf-8")
    paths["upgrade"].write_text(_FAKE_UPGRADE_MODULE, encoding="utf-8")
    return paths


def _run_skip_backup_check(
    tmp_path: Path,
    *,
    old_root: Path,
    inherited_pythonpath: str,
    reject: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    record = tmp_path / "record.json"
    driver = tmp_path / "skip_backup_driver.sh"
    driver.write_text(
        _SKIP_BACKUP_DRIVER_PREFIX + _function_source("verify_existing_upgrade_snapshot") + _SKIP_BACKUP_DRIVER_SUFFIX,
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = inherited_pythonpath
    env["RECORD"] = str(record)
    if reject:
        env["REJECT"] = "1"
    result = subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [_bash(), str(driver), str(old_root.parent), str(data_dir)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    return result, data_dir, record


def _write_snapshot(data_dir: Path, *, schema_versions: list[str]) -> Path:
    snapshot = data_dir / "pre-upgrade-dump-offline"
    snapshot.mkdir()
    payload = b"-- dump\n-- PostgreSQL database dump complete\n"
    (snapshot / "database.sql").write_bytes(payload)
    checksum = hashlib.sha256(payload).hexdigest()
    manifest = {"snapshot_for_upgrade": True, "dump_name": "database.sql", "dump_bytes": len(payload), "dump_sha256": checksum}
    (snapshot / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    restore_manifest = {"file_checksums": {"database.sql": checksum}, "schema_versions": schema_versions}
    (snapshot / "backup-info.json").write_text(json.dumps(restore_manifest), encoding="utf-8")
    return snapshot


def _seed_real_skip_backup_bundle(old_root: Path) -> None:
    """A bundle whose backend/src IS this repo's real tree (real module, no DB)."""
    runtime_python = old_root / "runtime" / "bin" / "python3"
    runtime_python.parent.mkdir(parents=True, exist_ok=True)
    runtime_python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    runtime_python.chmod(0o755)
    backend = old_root / "backend"
    backend.mkdir(parents=True, exist_ok=True)
    (backend / "src").symlink_to(_BACKEND_SRC, target_is_directory=True)
    (backend / "alembic.ini").symlink_to(_BACKEND_ROOT / "alembic.ini")


def test_skip_backup_accepts_a_verified_snapshot_against_the_incumbent_heads(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    paths = _seed_skip_backup_bundle(old_root)
    inherited = str(tmp_path / "inherited-site-packages")

    result, data_dir, record = _run_skip_backup_check(tmp_path, old_root=old_root, inherited_pythonpath=inherited)

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert result.stdout.strip() == str(data_dir / "pre-upgrade-dump-good")
    observed = json.loads(record.read_text(encoding="utf-8"))
    assert observed["data_dir"] == str(data_dir)
    assert observed["current_heads"] == ["head-incumbent"]
    assert observed["pythonpath"].split(os.pathsep) == [
        str(old_root / "backend" / "src"),
        str(paths["venv_site"]),
        str(paths["runtime_site"]),
        inherited,
    ]


def test_skip_backup_verifies_the_real_helper_with_a_stopped_stack(tmp_path: Path) -> None:
    """The documented second pass runs with Postgres stopped: no state/secrets, no live probe."""
    old_root = tmp_path / "install-root" / "current"
    _seed_real_skip_backup_bundle(old_root)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    from farna.launcher import upgrade as upgrade_module

    heads = upgrade_module._alembic_heads()
    assert heads
    assert "unknown" not in heads
    snapshot = _write_snapshot(data_dir, schema_versions=heads)

    result, _data_dir, _record = _run_skip_backup_check(tmp_path, old_root=old_root, inherited_pythonpath="")

    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    assert result.stdout.strip() == str(snapshot)
    assert not (data_dir / "state.json").exists()
    assert not (data_dir / "secrets.json").exists()


def test_skip_backup_real_helper_refuses_a_snapshot_of_a_different_schema(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    _seed_real_skip_backup_bundle(old_root)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_snapshot(data_dir, schema_versions=["stale-revision"])

    result, _data_dir, _record = _run_skip_backup_check(tmp_path, old_root=old_root, inherited_pythonpath="")

    assert result.returncode != 0
    assert not result.stdout
    assert "Refusing --skip-backup" in result.stderr


def test_skip_backup_pre_rebrand_bundle_dies_with_a_clean_message(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    upgrade = old_root / "backend" / "src" / "modulo" / "launcher" / "upgrade.py"
    upgrade.parent.mkdir(parents=True)
    upgrade.write_text("# pre-rebrand helper\n", encoding="utf-8")
    runtime_python = old_root / "runtime" / "bin" / "python3"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.symlink_to(sys.executable)

    result, _data_dir, _record = _run_skip_backup_check(tmp_path, old_root=old_root, inherited_pythonpath="")

    assert result.returncode != 0
    assert not result.stdout
    assert "pre-rebrand 'modulo'" in result.stderr
    assert "ImportError" not in result.stderr
    assert "Traceback" not in result.stderr


def test_skip_backup_bundle_without_a_helper_dies_with_a_clean_message(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    runtime_python = old_root / "runtime" / "bin" / "python3"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.symlink_to(sys.executable)

    result, _data_dir, _record = _run_skip_backup_check(tmp_path, old_root=old_root, inherited_pythonpath="")

    assert result.returncode != 0
    assert not result.stdout
    assert "predates the launcher upgrade helper" in result.stderr
    assert "Traceback" not in result.stderr


def test_skip_backup_refusal_leaves_the_helper_error_visible(tmp_path: Path) -> None:
    old_root = tmp_path / "install-root" / "current"
    _seed_skip_backup_bundle(old_root)

    result, _data_dir, _record = _run_skip_backup_check(
        tmp_path,
        old_root=old_root,
        inherited_pythonpath="",
        reject=True,
    )

    assert result.returncode != 0
    assert not result.stdout
    assert "snapshot-of-stale-schema" in result.stderr
