"""FAR-2569 — the installer's generated activation file (env.sh) is EXECUTED.

``scripts/install.sh`` writes ``<install-root>/env.sh`` from an UNQUOTED
heredoc, so every ``${...}`` in that body expands at INSTALL time. The
published ``bundle-v0.3.328`` linux-amd64 artifact aborted in the finalise
stage on a clean Ubuntu 22.04 (glibc 2.35) install with::

    scripts/install.sh: line 1081: FARNA_CONTROL_INSTALL_ROOT: unbound variable

because two body lines named variables that do not exist at install time — they
were meant as literal text for the generated file — so ``set -u`` killed the
installer AFTER ``current`` had been re-pointed. The PATH shim and ``env.sh``
were never written, leaving an unusable install.

The pre-existing text assertion could not catch it: it pinned the INSTALLER
SOURCE and asserted those buggy lines verbatim, so the defect was encoded as
the expected value. Text matching cannot distinguish "the script contains this
line" from "the generated file is correct"; only running the finalise stage
can. Hence this suite drives the REAL installer end to end (offline
``--from-bundle``, with a test-generated ed25519 trust key substituted into a
temporary copy of the script) and then:

* asserts the generated ``env.sh`` carries the RESOLVED install paths and no
  unexpanded install-time names;
* SOURCES the generated file under ``set -euo pipefail`` and asserts the
  exported values and PATH — including that PATH gains no empty component (an
  empty PATH entry means "current directory", which the escaped-name bug also
  produced);
* re-runs the same install with the historical defect restored and asserts the
  finalise stage fails, proving this gate detects the class rather than
  pinning today's bytes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

_REPO_ROOT = Path(__file__).resolve().parents[4]
_INSTALL_SH = _REPO_ROOT / "scripts" / "install.sh"

#: This module executes the shipped bash installer, so it needs a real POSIX
#: shell (``backend/tests/conftest.py`` skips it on Windows, Linux CI runs it).
#: ``install.sh`` is the Linux installer and refuses Darwin in preflight by
#: design, so the suite also pins Linux rather than skipping at run time.
pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        platform.system() != "Linux",
        reason="scripts/install.sh installs Linux only; on Darwin it refuses in preflight by design",
    ),
]

_VERSION_NUM = "1.2.3"
_RELEASE_TAG = f"bundle-v{_VERSION_NUM}"
_TRUST_KEY_ID = "modulo-2026-a"
_TRUST_KEY_LINE = re.compile(r'^TRUST_KEY_CURRENT_B64="(?P<key>[^"]*)"$', re.MULTILINE)
#: Host/installer-derived values that must not leak in from the machine running
#: the suite: an isolated install needs an isolated environment.
_ENV_KEYS_TO_DROP = (
    "XDG_STATE_HOME",
    "XDG_DATA_HOME",
    "VERSION",
    "SECRET_KEY",
    "FERNET_KEY",
    "FARNA_CONTROL_INSTALL_ROOT",
    "FARNA_CONTROL_BIN_DIR",
    "FARNA_CONTROL_DATA_DIR",
    "FARNA_CONTROL_LEGACY_SHIM_PATH",
    "FARNA_CONTROL_LEGACY_INSTALL_ROOT",
    "FARNA_CONTROL_LEGACY_USER_SHIM",
    "FARNA_CONTROL_INSTALL_ROOT",
    "FARNA_CONTROL_BIN_DIR",
    "FARNA_CONTROL_DATA_DIR",
    "FARNA_CONTROL_LEGACY_SHIM_PATH",
)


@dataclass(frozen=True)
class _Release:
    """A minimal, correctly signed offline release laid out the way the operator gets it."""

    bundle_dir: Path
    tarball_name: str


def _bash() -> str:
    resolved = shutil.which("bash")
    assert resolved is not None, "the installer is a bash script; bash must be on PATH to test it"
    return resolved


def _require_openssl_3() -> str:
    """install.sh verifies the manifest with ``pkeyutl -rawin`` (OpenSSL 3.0+)."""
    resolved = shutil.which("openssl")
    if resolved is None:
        pytest.skip("openssl is not installed; install.sh requires OpenSSL 3.0+ at install time")
    version = subprocess.run(  # noqa: S603 - resolved absolute path to the system openssl
        [resolved, "version"], capture_output=True, text=True, check=True, timeout=30
    )
    tokens = version.stdout.split()
    assert "OpenSSL" in tokens, f"unexpected `openssl version` output: {version.stdout!r}"
    major = int(tokens[tokens.index("OpenSSL") + 1].split(".")[0])
    if major < 3:
        pytest.skip(f"install.sh requires OpenSSL 3.0+; this host has {major}.x")
    return resolved


def _host_arch() -> str:
    machine = platform.machine().lower()
    resolved = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
    assert resolved is not None, f"unsupported test host architecture: {machine}"
    return resolved


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_mxc_tree(bundle_dir: Path, *, executor_bytes: bytes = b"#!/bin/sh\nexit 0\n") -> None:
    """Add the verified pinned MXC tree install.sh requires (FAR-3318)."""
    mxc_dir = bundle_dir / "mxc"
    mxc_dir.mkdir()
    executor = mxc_dir / "lxc-exec"
    executor.write_bytes(executor_bytes)
    executor.chmod(0o755)
    (mxc_dir / "LICENSE").write_text("MIT License\nCopyright (c) Microsoft Corporation.\n", encoding="utf-8")
    (mxc_dir / "build-info.json").write_text('{"platform": "linux-x64", "executor": "lxc-exec"}\n', encoding="utf-8")
    mxc_sums = "".join(f"{_sha256(mxc_dir / name)}  {name}\n" for name in ("lxc-exec", "LICENSE", "build-info.json"))
    (mxc_dir / "SHA256SUMS").write_text(mxc_sums, encoding="utf-8")


def _signed_release(
    tmp_path: Path,
    *,
    trust_key: Ed25519PrivateKey,
    launcher_script: str = "#!/bin/sh\nexit 0\n",
    version_num: str = _VERSION_NUM,
    executor_bytes: bytes = b"#!/bin/sh\nexit 0\n",
    with_mxc: bool = True,
) -> _Release:
    """Lay out ``--from-bundle``'s contract: bundle dir + adjacent signed tarball.

    ``install.sh`` requires the extracted bundle directory to be named after the
    archive (``farna-control-<version>-linux-<arch>``) and the signed manifest plus
    the tarball to sit BESIDE it. ``--from-bundle`` never extracts the tarball, so
    its bytes only need to match the manifest's sha256.
    """
    release_tag = f"bundle-v{version_num}"
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(parents=True)
    tarball_name = f"farna-control-{version_num}-linux-{_host_arch()}.tar.gz"
    tarball = artifacts / tarball_name
    tarball.write_bytes(b"placeholder-tarball-for-from-bundle-mode\n")

    bundle_dir = artifacts / tarball_name.removesuffix(".tar.gz")
    bundle_dir.mkdir()
    (bundle_dir / "VERSION").write_text(f"{release_tag}\n", encoding="utf-8")
    launcher = bundle_dir / "launcher"
    launcher.write_text(launcher_script, encoding="utf-8")
    launcher.chmod(0o755)
    if with_mxc:
        _write_mxc_tree(bundle_dir, executor_bytes=executor_bytes)
    # The bundle's internal manifest lists every shipped file with a "./" prefix.
    shipped = sorted(path.relative_to(bundle_dir).as_posix() for path in bundle_dir.rglob("*") if path.is_file() and path != bundle_dir / "SHA256SUMS")
    sums = "".join(f"{_sha256(bundle_dir / name)}  ./{name}\n" for name in shipped)
    (bundle_dir / "SHA256SUMS").write_text(sums, encoding="utf-8")

    manifest_payload = json.dumps(
        {
            "manifest_version": 1,
            "release": release_tag,
            "artifacts": [{"name": tarball_name, "sha256": _sha256(tarball)}],
        }
    ).encode()
    (artifacts / "RELEASE_MANIFEST.json").write_bytes(manifest_payload)
    signature = {"key_id": _TRUST_KEY_ID, "signature": trust_key.sign(manifest_payload).hex()}
    (artifacts / "RELEASE_MANIFEST.json.sig").write_text(json.dumps(signature), encoding="utf-8")
    return _Release(bundle_dir=bundle_dir, tarball_name=tarball_name)


def _installer_with_test_trust_key(tmp_path: Path, *, trust_key: Ed25519PrivateKey) -> Path:
    """A copy of the shipped installer whose embedded CURRENT key is the test key.

    The production trust store is compiled into the script, so an offline
    install in a test can only pass by substituting a key it holds the private
    half of. Only that ONE line changes — the finalise heredoc under test is
    the shipped text, byte for byte.
    """
    source = _INSTALL_SH.read_text(encoding="utf-8")
    match = _TRUST_KEY_LINE.search(source)
    assert match is not None, "install.sh must declare TRUST_KEY_CURRENT_B64 on its own line"
    assert match.group("key"), "this release provisions no CURRENT trust key; the install could never verify"
    public_b64 = base64.b64encode(trust_key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)).decode()
    patched = source[: match.start("key")] + public_b64 + source[match.end("key") :]
    assert patched != source, "the test trust key replaced nothing — the installer's key line changed shape"
    script = tmp_path / "install-with-test-trust-key.sh"
    script.write_text(patched, encoding="utf-8")
    script.chmod(0o755)
    return script


def _install_env(tmp_path: Path) -> dict[str, str]:
    """An isolated HOME, install root, shim dir and data dir, all inside tmp.

    ``FARNA_CONTROL_INSTALL_ROOT`` / ``FARNA_CONTROL_BIN_DIR`` are deliberately
    NOT set: a real operator install leaves them unset and takes the defaults
    under ``$HOME``. Exporting them here would define the very names the
    historical heredoc referenced, masking the unbound-variable abort this
    suite exists to catch.
    """
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if key not in _ENV_KEYS_TO_DROP}
    env.update(
        {
            "HOME": str(home),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
            # A real /usr/local/bin/modulo on the host must not gate this run.
            "FARNA_CONTROL_LEGACY_SHIM_PATH": str(tmp_path / "no-legacy-shim"),
        }
    )
    return env


def _default_install_root(env: dict[str, str]) -> Path:
    """Where an install with this environment lays itself out (install.sh's defaults)."""
    return Path(env["HOME"]) / ".local" / "opt" / "farna-control"


def _default_bin_dir(env: dict[str, str]) -> Path:
    return Path(env["HOME"]) / ".local" / "bin"


def _run_install(
    script: Path,
    release: _Release,
    env: dict[str, str],
    tmp_path: Path,
    *extra_args: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - resolved bash and test-owned paths
        [_bash(), str(script), "--from-bundle", str(release.bundle_dir), *extra_args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )


def _diagnose(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit {result.returncode}\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"


def test_finalise_writes_a_usable_env_sh_under_set_u(tmp_path: Path) -> None:
    """The shipped finalise stage must produce env.sh and must not abort under `set -u`."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    release = _signed_release(tmp_path, trust_key=trust_key)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    env = _install_env(tmp_path)

    result = _run_install(script, release, env, tmp_path)
    assert result.returncode == 0, f"the installer failed before finalise could write env.sh:\n{_diagnose(result)}"

    install_root = _default_install_root(env)
    bin_dir = _default_bin_dir(env)
    activation = install_root / "env.sh"
    assert activation.is_file(), "finalise did not write the activation file"
    text = activation.read_text(encoding="utf-8")

    # FAR-3318: the verified MXC executor tree is installed at the resolver's
    # <install_root>/mxc/<executor> path, executable, with its MIT licence.
    installed_mxc = install_root / "mxc"
    assert (installed_mxc / "lxc-exec").is_file()
    assert os.access(installed_mxc / "lxc-exec", os.X_OK)
    assert (installed_mxc / "LICENSE").is_file()
    assert "Copyright (c) Microsoft Corporation." in (installed_mxc / "LICENSE").read_text(encoding="utf-8")

    # The generated file carries RESOLVED paths, not install-time names.
    assert f'export FARNA_CONTROL_INSTALL_ROOT="{install_root}"' in text
    assert f'export FARNA_CONTROL_BIN_DIR="{bin_dir}"' in text
    assert f'export FARNA_CONTROL_INSTALL_ROOT="{install_root}"' in text
    assert f'export FARNA_CONTROL_BIN_DIR="{bin_dir}"' in text
    assert "${INSTALL_ROOT}" not in text
    assert "${BIN_DIR}" not in text
    assert "${FARNA_CONTROL_INSTALL_ROOT}" not in text
    assert "${FARNA_CONTROL_BIN_DIR}" not in text

    # The consuming shell's own PATH stays a literal reference (never expanded
    # at install time), and the bin dir IS resolved.
    assert 'case ":${PATH}:" in' in text
    assert f'*":{bin_dir}:"*)' in text
    assert f'export PATH="{bin_dir}:${{PATH}}"' in text

    # The shim keeps its argv passthrough (a `$@` eaten at install time would
    # make `farna-control <args>` silently drop every argument), and it states
    # the install root so `farna-control upgrade` resolves THIS install even
    # when it is not at the default root (FAR-2571).
    shim = (bin_dir / "farna-control").read_text(encoding="utf-8")
    assert f'exec "{install_root}/current/launcher" "$@"' in shim
    assert f'export FARNA_CONTROL_INSTALL_ROOT="{install_root}"' in shim

    # EXECUTE the generated file the way an operator does: a strict shell
    # (`set -euo pipefail`) must source it without an unbound-variable abort,
    # and the exported values must be the resolved paths.
    sourced = subprocess.run(  # noqa: S603 - resolved bash and a test-generated file
        [
            _bash(),
            "-c",
            'set -euo pipefail\nsource "$1"\nprintf "%s\\n" "${FARNA_CONTROL_INSTALL_ROOT}" "${FARNA_CONTROL_BIN_DIR}" "${FARNA_CONTROL_INSTALL_ROOT}" "${FARNA_CONTROL_BIN_DIR}" "${PATH}"',
            "env-sh-harness",
            str(activation),
        ],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": env["HOME"]},
        timeout=60,
        check=False,
    )
    assert sourced.returncode == 0, f"sourcing the generated env.sh failed under `set -u`:\n{_diagnose(sourced)}"
    exported = sourced.stdout.splitlines()
    assert len(exported) == 5, f"unexpected sourcing output: {sourced.stdout!r}"
    assert exported[0] == str(install_root)
    assert exported[1] == str(bin_dir)
    assert exported[2] == str(install_root)
    assert exported[3] == str(bin_dir)
    # The last line is the PATH a sourcing shell ends up with: the bin dir
    # prepended exactly once, and no empty component (which would mean "the
    # current directory" is on PATH).
    assert exported[4] == f"{bin_dir}:/usr/bin:/bin"
    assert "::" not in exported[4], "PATH gained an EMPTY component (an empty PATH entry means the current directory)"
    assert not exported[4].startswith(":"), "PATH starts with an empty component (an empty PATH entry means the current directory)"


def test_upgrade_replaces_the_installed_mxc_executor_tree(tmp_path: Path) -> None:
    """FAR-3318: an upgrade replaces <install_root>/mxc with the new bundle's tree."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    install_root = _default_install_root(env)

    first = _signed_release(tmp_path / "v1", trust_key=trust_key, version_num="1.2.3", executor_bytes=b"#!/bin/sh\necho v1\n")
    result = _run_install(script, first, env, tmp_path)
    assert result.returncode == 0, f"first install failed:\n{_diagnose(result)}"
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"#!/bin/sh\necho v1\n"

    # Tamper with the installed tree, then install the next version: the
    # upgrade must replace the whole tree with the newly verified bundle's.
    (install_root / "mxc" / "lxc-exec").write_bytes(b"tampered")
    second = _signed_release(tmp_path / "v2", trust_key=trust_key, version_num="1.2.4", executor_bytes=b"#!/bin/sh\necho v2\n")
    result = _run_install(script, second, env, tmp_path)
    assert result.returncode == 0, f"upgrade install failed:\n{_diagnose(result)}"
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"#!/bin/sh\necho v2\n"
    assert "Copyright (c) Microsoft Corporation." in (install_root / "mxc" / "LICENSE").read_text(encoding="utf-8")


def test_a_failed_current_swap_rolls_back_the_new_mxc_tree(tmp_path: Path) -> None:
    """FAR-3318 Major 6: publishing mxc and switching `current` roll back together."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    install_root = _default_install_root(env)

    first = _signed_release(tmp_path / "v1", trust_key=trust_key, version_num="1.2.3", executor_bytes=b"#!/bin/sh\necho v1\n")
    result = _run_install(script, first, env, tmp_path)
    assert result.returncode == 0, f"first install failed:\n{_diagnose(result)}"
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"#!/bin/sh\necho v1\n"

    real_mv = shutil.which("mv")
    assert real_mv is not None, "the installer needs mv on PATH"
    shim_dir = tmp_path / "mv-shim"
    shim_dir.mkdir()
    mv_shim = shim_dir / "mv"
    mv_shim.write_text(
        f'#!/bin/sh\nfor last in "$@"; do :; done\ncase "$last" in\n  */current) echo "simulated current-swap failure" >&2; exit 1 ;;\nesac\nexec "{real_mv}" "$@"\n',
        encoding="utf-8",
    )
    mv_shim.chmod(0o755)
    failing_env = {**env, "PATH": f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"}

    second = _signed_release(tmp_path / "v2", trust_key=trust_key, version_num="1.2.4", executor_bytes=b"#!/bin/sh\necho v2\n")
    result = _run_install(script, second, failing_env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "could not switch the current symlink" in combined
    # The previous `current` and the matching previous MXC tree both survive.
    assert (install_root / "current").resolve() == (install_root / "versions" / "1.2.3").resolve()
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"#!/bin/sh\necho v1\n"
    assert "Copyright (c) Microsoft Corporation." in (install_root / "mxc" / "LICENSE").read_text(encoding="utf-8")
    assert not list(install_root.glob(".mxc.previous.*"))
    assert not list(install_root.glob(".mxc.staging.*"))
    assert not list(install_root.glob(".current.new.*"))


def test_a_bundle_without_the_mxc_executor_is_refused_before_install(tmp_path: Path) -> None:
    """FAR-3318: a missing executor fails closed, before any install-root mutation."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    release = _signed_release(tmp_path, trust_key=trust_key)
    # Remove the executor and rebuild both checksum manifests so the failure is
    # the explicit missing-executor gate, not a generic checksum mismatch.
    (release.bundle_dir / "mxc" / "lxc-exec").unlink()
    mxc_sums = "".join(f"{_sha256(path)}  {path.name}\n" for path in sorted((release.bundle_dir / "mxc").iterdir()) if path.name != "SHA256SUMS")
    (release.bundle_dir / "mxc" / "SHA256SUMS").write_text(mxc_sums, encoding="utf-8")
    outer = "".join(f"{_sha256(path)}  ./{path.relative_to(release.bundle_dir).as_posix()}\n" for path in sorted(release.bundle_dir.rglob("*")) if path.is_file() and path != release.bundle_dir / "SHA256SUMS")
    (release.bundle_dir / "SHA256SUMS").write_text(outer, encoding="utf-8")

    result = _run_install(script, release, env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "mxc/lxc-exec" in combined
    assert "missing" in combined
    assert not (_default_install_root(env) / "current").exists()


def test_a_tampered_mxc_executor_digest_fails_the_install(tmp_path: Path) -> None:
    """FAR-3318: a modified executor fails the MXC checksum gate closed."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    release = _signed_release(tmp_path, trust_key=trust_key)
    (release.bundle_dir / "mxc" / "lxc-exec").write_bytes(b"#!/bin/sh\necho tampered\n")
    # Rewrite only the outer bundle manifest to match, so the failure must come
    # from the MXC tree's own SHA256SUMS verification.
    outer = "".join(f"{_sha256(path)}  ./{path.relative_to(release.bundle_dir).as_posix()}\n" for path in sorted(release.bundle_dir.rglob("*")) if path.is_file() and path != release.bundle_dir / "SHA256SUMS")
    (release.bundle_dir / "SHA256SUMS").write_text(outer, encoding="utf-8")

    result = _run_install(script, release, env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "bundle integrity check FAILED for lxc-exec" in combined
    assert not (_default_install_root(env) / "current").exists()


def test_a_pre_mxc_bundle_without_mxc_is_accepted(tmp_path: Path) -> None:
    """FAR-3501: a bundle cut before MXC (no mxc/ declared) still installs."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    release = _signed_release(tmp_path, trust_key=trust_key, version_num="0.4.10", with_mxc=False)

    result = _run_install(script, release, env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode == 0, f"a pre-MXC bundle was refused:\n{_diagnose(result)}"
    assert "pre-MXC bundle" in combined
    install_root = _default_install_root(env)
    assert (install_root / "current").is_symlink()
    assert (install_root / "current").resolve() == (install_root / "versions" / "0.4.10").resolve()
    assert not (install_root / "mxc").exists()


def test_a_pre_mxc_bundle_leaves_an_existing_mxc_tree_untouched(tmp_path: Path) -> None:
    """FAR-3501: installing a pre-MXC bundle keeps the installed executor tree."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    install_root = _default_install_root(env)

    first = _signed_release(tmp_path / "v1", trust_key=trust_key, version_num="0.4.10", executor_bytes=b"#!/bin/sh\necho mxc\n")
    result = _run_install(script, first, env, tmp_path)
    assert result.returncode == 0, f"first install failed:\n{_diagnose(result)}"
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"#!/bin/sh\necho mxc\n"

    second = _signed_release(tmp_path / "v2", trust_key=trust_key, version_num="0.4.9", with_mxc=False)
    result = _run_install(script, second, env, tmp_path)
    assert result.returncode == 0, f"pre-MXC install failed:\n{_diagnose(result)}"
    assert (install_root / "mxc" / "lxc-exec").read_bytes() == b"#!/bin/sh\necho mxc\n"
    assert (install_root / "mxc" / "LICENSE").is_file()


def test_a_bundle_missing_mxc_that_its_manifest_declares_is_refused(tmp_path: Path) -> None:
    """FAR-3501: a declared mxc/ tree that is absent is still a malformed bundle."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    release = _signed_release(tmp_path, trust_key=trust_key)
    shutil.rmtree(release.bundle_dir / "mxc")

    result = _run_install(script, release, env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "malformed bundle: the MXC executor directory mxc/ is missing although the bundle SHA256SUMS declares it" in combined
    assert not (_default_install_root(env) / "current").exists()


@pytest.mark.parametrize("manifest_bytes", [b"", b"\n\n"], ids=["empty", "blank-lines"])
def test_a_pre_mxc_bundle_with_an_empty_manifest_is_refused(tmp_path: Path, manifest_bytes: bytes) -> None:
    """FAR-3501: a pre-MXC bundle whose SHA256SUMS verifies no entries is refused."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    env = _install_env(tmp_path)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    release = _signed_release(tmp_path, trust_key=trust_key, version_num="0.4.10", with_mxc=False)
    (release.bundle_dir / "SHA256SUMS").write_bytes(manifest_bytes)

    result = _run_install(script, release, env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "malformed bundle: " in combined
    assert "lists no entries to verify" in combined
    assert not (_default_install_root(env) / "current").exists()


def test_the_historical_unbound_heredoc_fails_the_finalise_stage(tmp_path: Path) -> None:
    """Proof this gate detects the FAR-2569 class, not merely today's bytes.

    The published defect is restored in a copy of the script and the SAME
    end-to-end install is run: it must abort in finalise with an unbound
    variable, exactly as reported by the operator.
    """
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    release = _signed_release(tmp_path, trust_key=trust_key)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)

    source = script.read_text(encoding="utf-8")
    restored = source
    for fixed, historical in (
        ('export FARNA_CONTROL_INSTALL_ROOT="${INSTALL_ROOT}"', 'export FARNA_CONTROL_INSTALL_ROOT="${FARNA_CONTROL_INSTALL_ROOT}"'),
        ('export FARNA_CONTROL_BIN_DIR="${BIN_DIR}"', 'export FARNA_CONTROL_BIN_DIR="${FARNA_CONTROL_BIN_DIR}"'),
    ):
        assert fixed in restored, f"the fix this test guards is gone from install.sh: {fixed}"
        restored = restored.replace(fixed, historical)
    assert restored != source, "restoring the historical defect changed nothing"
    mutated = tmp_path / "install-historical-defect.sh"
    mutated.write_text(restored, encoding="utf-8")
    mutated.chmod(0o755)

    env = _install_env(tmp_path)
    result = _run_install(mutated, release, env, tmp_path)
    combined = result.stdout + result.stderr

    assert result.returncode != 0, f"the historical defect did NOT fail the install:\n{_diagnose(result)}"
    assert "FARNA_CONTROL_INSTALL_ROOT: unbound variable" in combined
    assert "Failing stage    : finalise (PATH shim and summary)" in combined
    # The failure lands AFTER `current` was re-pointed: that is why the install
    # is unusable rather than merely noisy.
    assert (_default_install_root(env) / "current").is_symlink()


def test_a_pre_rename_install_root_and_shim_are_migrated(tmp_path: Path) -> None:
    """FAR-2571: an install created before the rename is migrated, not orphaned.

    The rebrand moved the user install root and the PATH shim. A machine that
    ran the pre-rename installer must not end up with two half-installs: the old
    root is carried over, the marker is renamed, and the old shim is removed.
    """
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    release = _signed_release(tmp_path, trust_key=trust_key)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    env = _install_env(tmp_path)

    install_root = _default_install_root(env)
    bin_dir = _default_bin_dir(env)
    legacy_root = Path(env["HOME"]) / ".local" / "opt" / "modulo"
    (legacy_root / "versions" / "0.9.0").mkdir(parents=True)
    (legacy_root / ".modulo-native-install").write_text("managed_by=install.sh\n", encoding="utf-8")
    legacy_shim = bin_dir / "modulo"
    bin_dir.mkdir(parents=True, exist_ok=True)
    legacy_shim.write_text(f'#!/bin/sh\nexec "{legacy_root}/current/launcher" "$@"\n', encoding="utf-8")
    legacy_shim.chmod(0o755)

    result = _run_install(script, release, env, tmp_path)
    assert result.returncode == 0, f"the installer failed while migrating a pre-rename install:\n{_diagnose(result)}"
    assert (install_root / "versions" / "0.9.0").is_dir(), "the pre-rename version tree was not carried over"
    assert not legacy_root.exists(), "the pre-rename install root was left behind (a half-migrated install)"
    assert (install_root / ".farna-control-native-install").is_file(), "the install marker was not renamed"
    assert not legacy_shim.exists(), "the pre-rename PATH shim was left behind"
    assert (bin_dir / "farna-control").is_file(), "the farna-control PATH shim was not written"


def test_an_unrelated_modulo_shim_is_left_untouched(tmp_path: Path) -> None:
    """FAR-2571: only a shim that targets the legacy root is removed.

    A user-owned binary at ``~/.local/bin/modulo`` is unrelated to the installer
    and must survive a fresh install unchanged.
    """
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    release = _signed_release(tmp_path, trust_key=trust_key)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    env = _install_env(tmp_path)

    install_root = _default_install_root(env)
    bin_dir = _default_bin_dir(env)
    bin_dir.mkdir(parents=True, exist_ok=True)
    user_shim = bin_dir / "modulo"
    user_content = "#!/bin/sh\necho user-owned\n"
    user_shim.write_text(user_content, encoding="utf-8")
    user_shim.chmod(0o755)

    result = _run_install(script, release, env, tmp_path)
    assert result.returncode == 0, f"the installer failed on an unrelated modulo shim:\n{_diagnose(result)}"
    assert user_shim.is_file(), "the installer deleted an unrelated user-owned modulo shim"
    assert user_shim.read_text(encoding="utf-8") == user_content, "the installer rewrote an unrelated user-owned modulo shim"
    assert (install_root / "current").is_symlink(), "the install did not complete"


def test_two_install_roots_is_refused_rather_than_guessed(tmp_path: Path) -> None:
    """FAR-2571: both a pre-rename and a post-rename root -> refuse, never guess."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    release = _signed_release(tmp_path, trust_key=trust_key)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    env = _install_env(tmp_path)

    install_root = _default_install_root(env)
    legacy_root = Path(env["HOME"]) / ".local" / "opt" / "modulo"
    legacy_root.mkdir(parents=True)
    install_root.mkdir(parents=True)

    result = _run_install(script, release, env, tmp_path)
    combined = result.stdout + result.stderr
    assert result.returncode != 0, f"the installer guessed between two install roots:\n{_diagnose(result)}"
    assert "found BOTH a pre-rebrand install" in combined
    assert legacy_root.is_dir(), "the ambiguous pre-rename root was mutated"


def test_start_flag_runs_the_installed_launcher_once(tmp_path: Path) -> None:
    """FAR-3029: ``--start`` runs the freshly installed shim as ``start --detach``."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    marker = tmp_path / "start-marker.txt"
    launcher_script = f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{marker.as_posix()}"\n'
    release = _signed_release(tmp_path, trust_key=trust_key, launcher_script=launcher_script)
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    env = _install_env(tmp_path)

    result = _run_install(script, release, env, tmp_path, "--start")

    assert result.returncode == 0, f"the installer failed with --start:\n{_diagnose(result)}"
    assert marker.is_file(), f"--start did not run the installed launcher:\n{_diagnose(result)}"
    # The shim execs the launcher with the caller's argv unchanged.
    assert marker.read_text(encoding="utf-8").splitlines()[-1] == "start --detach"
    assert "Farna Control started; the URL above is the UI." in (result.stdout + result.stderr)


def test_start_flag_failure_warns_but_still_exits_zero(tmp_path: Path) -> None:
    """FAR-3029: the install succeeded, so a failed --start must not fail it."""
    _require_openssl_3()
    trust_key = Ed25519PrivateKey.generate()
    release = _signed_release(tmp_path, trust_key=trust_key, launcher_script="#!/bin/sh\nexit 7\n")
    script = _installer_with_test_trust_key(tmp_path, trust_key=trust_key)
    env = _install_env(tmp_path)

    result = _run_install(script, release, env, tmp_path, "--start")
    combined = result.stdout + result.stderr

    assert result.returncode == 0, f"a --start failure failed the install:\n{_diagnose(result)}"
    assert "exited 7" in combined
    assert "the install itself succeeded" in combined
