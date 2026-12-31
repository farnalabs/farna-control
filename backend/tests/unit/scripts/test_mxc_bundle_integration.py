"""FAR-3318: MXC executor bundle integration contract tests.

These cover the packaging seams added on top of the pinned MXC build:

* ``scripts/mxc_bundle_stage.py`` stages a verified artefact into a bundle and
  fails closed on a missing executor, a tampered digest, a missing licence or a
  symlink;
* the staged layout is exactly the product resolver's
  ``<install_root>/mxc/<executor>`` for every pin platform (proved by calling
  the real ``resolve_mxc_executor``, not by restating the path in the test);
* the Linux installer, macOS bundle build and Windows payload/installer wire the
  shared staging/smoke helpers, the macOS/Windows launchers export the install
  root the resolver reads, and the Windows installer requires and signs the MXC
  binaries;
* ``scripts/mxc_gates.py`` supports the reusable workflow's platform filter.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPTS_DIR = REPO_ROOT / "scripts"
SHIPPED_PIN_PATH = REPO_ROOT / "deploy" / "mxc" / "PIN.json"
SHIPPED_PIN: dict[str, Any] = json.loads(SHIPPED_PIN_PATH.read_text(encoding="utf-8"))
STAGE_SCRIPT = SCRIPTS_DIR / "mxc_bundle_stage.py"
SMOKE_SCRIPT = SCRIPTS_DIR / "mxc_bundle_smoke.py"
GATES_SCRIPT = SCRIPTS_DIR / "mxc_gates.py"

_SYS_PLATFORM = {"processcontainer": "win32", "bubblewrap": "linux", "seatbelt": "darwin"}


def _platform(platform_id: str) -> dict[str, Any]:
    return next(entry for entry in SHIPPED_PIN["platforms"] if entry["id"] == platform_id)


def _run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _provider_def(root: Path) -> None:
    posture = SHIPPED_PIN["telemetry_posture"]
    out = root / "x86_64-unknown-linux-gnu" / "release" / "build" / "mxc-sdk-fixture" / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "provider_def.rs").write_text("\n".join(posture["provider_def_must_contain"]) + "\n", encoding="utf-8")


def _source_root(tmp_path: Path) -> Path:
    root = tmp_path / "mxc-src"
    root.mkdir(parents=True, exist_ok=True)
    licence = root / SHIPPED_PIN["licence_file"]
    licence.write_text("\n".join(SHIPPED_PIN["licence_text_must_contain"]) + "\n", encoding="utf-8")
    return root


def _stage_artefact(tmp_path: Path, platform_id: str) -> Path:
    platform = _platform(platform_id)
    release_dir = tmp_path / f"release-{platform_id}"
    release_dir.mkdir(parents=True, exist_ok=True)
    for asset in platform["assets"]:
        (release_dir / asset).write_bytes(b"\x7fELF fixture " + asset.encode())
    provider_root = tmp_path / f"target-{platform_id}"
    _provider_def(provider_root)
    out_dir = tmp_path / "artefacts" / platform_id
    result = _run_script(
        GATES_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        platform_id,
        "--from",
        str(release_dir),
        "--source-root",
        str(_source_root(tmp_path / f"source-{platform_id}")),
        "--provider-def-root",
        str(provider_root),
        "--out",
        str(out_dir),
    )
    assert result.returncode == 0, result.stderr
    return out_dir


@pytest.mark.parametrize("platform_id", [entry["id"] for entry in SHIPPED_PIN["platforms"]])
def test_staged_layout_equals_the_product_resolver_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform_id: str) -> None:
    platform = _platform(platform_id)
    artefact = _stage_artefact(tmp_path, platform_id)
    bundle_root = tmp_path / f"bundle-{platform_id}"
    result = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        platform_id,
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(bundle_root / "mxc"),
    )
    assert result.returncode == 0, result.stderr

    mxc_dir = bundle_root / "mxc"
    executor_path = mxc_dir / platform["executor"]
    assert executor_path.is_file()
    assert (mxc_dir / "LICENSE").is_file()
    assert (mxc_dir / "SHA256SUMS").is_file()
    assert (mxc_dir / "build-info.json").is_file()
    if platform_id.startswith(("linux-", "macos-")) and sys.platform != "win32":
        assert executor_path.stat().st_mode & stat.S_IXUSR

    monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
    from farna.core.runtime_provider.process_sandbox import resolve_mxc_executor

    # Windows has no POSIX executable bit; on a POSIX test host the product
    # resolver's host-level os.access(X_OK) check still needs the simulated
    # windows-x64 file executable.
    if os.name == "posix" and platform["containment"] == "processcontainer":
        executor_path.chmod(0o755)
    resolved = resolve_mxc_executor(install_root=str(bundle_root), platform=_SYS_PLATFORM[platform["containment"]])
    assert resolved is not None
    assert Path(resolved).resolve() == executor_path.resolve()
    assert Path(resolved).parent == bundle_root / "mxc"


def test_missing_executor_fails_staging(tmp_path: Path) -> None:
    platform = _platform("linux-x64")
    artefact = _stage_artefact(tmp_path, "linux-x64")
    (artefact / platform["executor"]).unlink()
    result = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(tmp_path / "bundle" / "mxc"),
    )
    assert result.returncode == 1
    assert platform["executor"] in result.stderr
    assert "missing" in result.stderr


def test_tampered_executor_digest_fails_staging(tmp_path: Path) -> None:
    platform = _platform("linux-x64")
    artefact = _stage_artefact(tmp_path, "linux-x64")
    executor = artefact / platform["executor"]
    executor.write_bytes(executor.read_bytes() + b"tampered")
    result = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(tmp_path / "bundle" / "mxc"),
    )
    assert result.returncode == 1
    assert "sha256" in result.stderr.lower()


def test_missing_licence_fails_staging(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    (artefact / "LICENSE").unlink()
    result = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(tmp_path / "bundle" / "mxc"),
    )
    assert result.returncode == 1
    assert "LICENSE" in result.stderr


def test_symlink_inside_the_artefact_is_rejected(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    target = artefact / "LICENSE"
    link = artefact / "EXTRA-LINK"
    try:
        link.symlink_to(target.name)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    result = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(tmp_path / "bundle" / "mxc"),
    )
    assert result.returncode == 1
    assert "symlink" in result.stderr


def test_verify_detects_a_tampered_staged_tree(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    destination = tmp_path / "bundle" / "mxc"
    staged = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(destination),
    )
    assert staged.returncode == 0, staged.stderr
    (destination / "lxc-exec").write_bytes(b"tampered after staging")
    result = _run_script(
        STAGE_SCRIPT,
        "verify",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(destination),
    )
    assert result.returncode == 1
    assert "sha256" in result.stderr.lower()


def test_matrix_platform_filter_and_artefact_outputs() -> None:
    result = _run_script(GATES_SCRIPT, "matrix", "--pin", str(SHIPPED_PIN_PATH), "--platforms", "linux-x64")
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    matrix = json.loads(outputs["matrix"])
    assert [entry["id"] for entry in matrix["include"]] == ["linux-x64"]
    assert outputs["platforms"] == "linux-x64"
    assert json.loads(outputs["artefacts"]) == {"linux-x64": "mxc-linux-x64"}


def test_matrix_rejects_an_unknown_platform_as_cannot_run() -> None:
    result = _run_script(GATES_SCRIPT, "matrix", "--pin", str(SHIPPED_PIN_PATH), "--platforms", "not-a-platform")
    assert result.returncode == 2
    assert "unknown platform" in result.stderr


def test_verify_artefacts_can_be_filtered_to_the_requested_platforms(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    root = tmp_path / "downloaded"
    root.mkdir()
    shutil.copytree(artefact, root / "linux-x64")
    result = _run_script(
        GATES_SCRIPT,
        "verify-artefacts",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--root",
        str(root),
        "--platforms",
        "linux-x64",
    )
    assert result.returncode == 0, result.stderr
    assert "1 platforms match the pin" in result.stdout


def _load_smoke_module() -> Any:
    loader = SourceFileLoader("mxc_bundle_smoke_test_module", str(SMOKE_SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def test_verify_artefacts_accepts_a_single_flattened_download(tmp_path: Path) -> None:
    """download-artifact flattens one matched artefact directly into the download path."""
    artefact = _stage_artefact(tmp_path, "windows-x64")
    result = _run_script(
        GATES_SCRIPT,
        "verify-artefacts",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--root",
        str(artefact),
        "--platforms",
        "windows-x64",
    )
    assert result.returncode == 0, result.stderr
    assert "1 platforms match the pin" in result.stdout

    subjects = _run_script(
        GATES_SCRIPT,
        "attest-subjects",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--root",
        str(artefact),
        "--platforms",
        "windows-x64",
    )
    assert subjects.returncode == 0, subjects.stderr
    assert "wxc-exec.exe" in subjects.stdout


def test_smoke_rejects_a_resolver_fallback_to_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A binary on PATH must not satisfy the bundled-layout smoke."""
    module = _load_smoke_module()
    assert module._SYS_PLATFORM_BY_CONTAINMENT is module.mxc_request.shared.SYS_PLATFORM_BY_CONTAINMENT

    platform = _platform("linux-x64")
    install_root = tmp_path / "install-root"
    (install_root / "mxc").mkdir(parents=True)
    from farna.core.runtime_provider import process_sandbox

    monkeypatch.setattr(
        process_sandbox,
        "resolve_mxc_executor",
        lambda **kwargs: str(tmp_path / "somewhere-else" / platform["executor"]),
    )
    with pytest.raises(process_sandbox.SandboxExecutorUnavailableError):
        module.resolve_bundled_executor(platform, install_root)


def _seed_smoke_root(tmp_path: Path, platform_id: str) -> tuple[Any, Path, Path]:
    module = _load_smoke_module()
    platform = _platform(platform_id)
    install_root = tmp_path / "install-root"
    mxc_dir = install_root / "mxc"
    mxc_dir.mkdir(parents=True)
    (mxc_dir / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    executor = mxc_dir / platform["executor"]
    executor.write_bytes(b"fixture")
    if sys.platform != "win32":
        executor.chmod(0o755)
    return module, install_root, executor


def test_smoke_classifies_an_unsupported_host_only_when_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module, install_root, executor = _seed_smoke_root(tmp_path, "linux-x64")
    monkeypatch.setattr(module, "resolve_bundled_executor", lambda entry, root: str(executor))
    structured = module.mxc_request.shared.BackendUnsupportedError("The OS-sandbox executor 'x' reported no usable bubblewrap containment backend (available: ['lxc']).")
    monkeypatch.setattr(module.mxc_request, "run_probe_for_platform", lambda *args, **kwargs: (_ for _ in ()).throw(structured))

    unsupported = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="linux-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=True,
    )
    assert unsupported == module.EXIT_UNSUPPORTED
    assert "mxc_bundle_smoke=unsupported" in capsys.readouterr().out

    failed = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="linux-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=False,
    )
    assert failed == module.EXIT_FAILED
    assert "bundled MXC probe failed" in capsys.readouterr().err

    # An unstructured ProbeError (executor crash / stderr text that merely
    # mentions "bubblewrap") is NEVER classified as unsupported.
    generic = module.mxc_request.shared.ProbeError("bubblewrap failed: no usable bubblewrap containment backend")
    monkeypatch.setattr(module.mxc_request, "run_probe_for_platform", lambda *args, **kwargs: (_ for _ in ()).throw(generic))
    failed_again = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="linux-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=True,
    )
    assert failed_again == module.EXIT_FAILED
    assert "no usable" in capsys.readouterr().err


def test_smoke_macos_reports_the_seatbelt_tier_from_the_execution_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module, install_root, executor = _seed_smoke_root(tmp_path, "macos-x64")
    monkeypatch.setattr(module, "resolve_bundled_executor", lambda entry, root: str(executor))
    calls: list[list[str]] = []

    def _fake_executor(_executor: str, args: list[str]) -> Any:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, b"MXC_PROBE_OK", b"")

    monkeypatch.setattr(module.mxc_request, "_run_executor", _fake_executor)
    code = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="macos-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=False,
    )
    captured = capsys.readouterr()
    assert code == module.EXIT_OK, captured.err
    assert calls[0][0] == "--config"
    assert "mxc_bundle_smoke=pass" in captured.out
    assert "tier=seatbelt" in captured.out
    assert "execution_exit=0" in captured.out


def test_smoke_windows_requires_tier_and_runs_a_sandboxed_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module, install_root, executor = _seed_smoke_root(tmp_path, "windows-x64")
    monkeypatch.setattr(module, "resolve_bundled_executor", lambda entry, root: str(executor))
    probes: list[str] = []

    def _fake_probe(_pin: dict[str, Any], _platform_id: str, _executor: str, _out_path: Path) -> dict[str, Any]:
        probes.append("probe")
        return {"platform": "windows-x64", "tier": "appcontainer"}

    def _fake_executor(_executor: str, args: list[str]) -> Any:
        probes.append("execution")
        assert args[0] == "--config"
        return subprocess.CompletedProcess(args, 0, b"MXC_PROBE_OK", b"")

    monkeypatch.setattr(module.mxc_request, "run_probe_for_platform", _fake_probe)
    monkeypatch.setattr(module.mxc_request, "_run_executor", _fake_executor)
    code = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="windows-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=False,
    )
    assert code == module.EXIT_OK, capsys.readouterr().err
    assert probes == ["probe", "execution"]
    assert "execution_exit=0" in capsys.readouterr().out

    def _missing_tier(_pin: dict[str, Any], _platform_id: str, _executor: str, _out_path: Path) -> dict[str, Any]:
        return {"platform": "windows-x64"}

    monkeypatch.setattr(module.mxc_request, "run_probe_for_platform", _missing_tier)
    code = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="windows-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=True,
    )
    assert code == module.EXIT_FAILED
    assert "no usable tier" in capsys.readouterr().err

    def _failing_executor(_executor: str, args: list[str]) -> Any:
        return subprocess.CompletedProcess(args, 1, b"MXC_PROBE_OK", b"access denied")

    monkeypatch.setattr(module.mxc_request, "run_probe_for_platform", _fake_probe)
    monkeypatch.setattr(module.mxc_request, "_run_executor", _failing_executor)
    code = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="windows-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=False,
    )
    assert code == module.EXIT_FAILED
    assert "execution probe failed" in capsys.readouterr().err

    # A malformed Windows probe JSON (no tier) is rejected by the shared parser.
    with pytest.raises(module.mxc_request.shared.ProbeError, match="missing the required 'tier'"):
        module.mxc_request.shared.parse_windows_probe("wxc-exec.exe", 0, b'{"needsDaclAugmentation":false}', b"")


def test_smoke_fails_closed_when_the_bundled_licence_is_missing(tmp_path: Path) -> None:
    module = _load_smoke_module()
    install_root = tmp_path / "install-root"
    (install_root / "mxc").mkdir(parents=True)
    code = module.run_smoke(
        pin_path=SHIPPED_PIN_PATH,
        platform_id="linux-x64",
        install_root=install_root,
        out_path=tmp_path / "probe.out",
        allow_unsupported=True,
    )
    assert code == module.EXIT_FAILED


def test_linux_installer_stages_and_verifies_the_mxc_tree() -> None:
    source = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    assert 'MXC_EXECUTOR_NAME="lxc-exec"' in source
    assert "verify_bundle_mxc" in source
    assert 'verify_sums_in_dir "${mxc_dir}"' in source
    assert 'destination="${INSTALL_ROOT}/mxc"' in source
    # FAR-3318 Major 6: the tree is staged + verified BEFORE `current` is
    # swapped, published paired with the swap, and rolled back if the swap
    # fails; the old post-swap installer order is gone.
    assert "stage_mxc_tree()" in source
    assert "publish_mxc_tree()" in source
    assert "rollback_mxc_tree()" in source
    layout = source[source.index('stage_mxc_tree "${target}"') :]
    assert layout.index("stage_mxc_tree") < layout.index("publish_mxc_tree") < layout.index("mv -Tf")
    assert "install_mxc_tree" not in source
    assert "mxc/LICENSE" in source


def test_linux_deb_packages_the_mxc_tree_at_the_install_root_path() -> None:
    source = (REPO_ROOT / "scripts" / "linux" / "build-deb.sh").read_text(encoding="utf-8")
    assert "mxc/lxc-exec" in source
    assert "mxc/LICENSE" in source
    assert "mxc/SHA256SUMS" in source
    assert 'cp -a -- "${VERSIONED}/mxc/." "${PKGROOT}${INSTALL_PREFIX}/mxc/"' in source
    assert '[[ -x "${PKGROOT}${INSTALL_PREFIX}/mxc/lxc-exec" ]]' in source


def test_macos_launcher_exports_the_install_root_and_bundle_stages_mxc() -> None:
    script = (REPO_ROOT / "scripts" / "macos" / "build-native-bundle.sh").read_text(encoding="utf-8")
    assert 'setenv("FARNA_CONTROL_INSTALL_ROOT", bundle, 1);' in script
    assert "MXC_ARTIFACT_DIR=${6:-}" in script
    assert "scripts/mxc_bundle_stage.py" in script
    assert '--destination "${BUNDLE_ROOT}/mxc"' in script
    assert "mxc_bundle_contract_gate" in script
    assert 'bundle / "mxc" / "mxc-exec-mac"' in script
    # The layout block no longer repeats the licence/executor checks owned by
    # mxc_bundle_stage/mxc_gates, and the gate reuses mxc_gates' Mach-O parser.
    layout = script[script.index("# BEGIN mxc_bundle_layout") : script.index("# END mxc_bundle_layout")]
    assert "mxc/LICENSE" not in layout
    assert '[[ -x "${BUNDLE_ROOT}/mxc/mxc-exec-mac" ]]' not in layout
    assert '[[ -s "${BUNDLE_ROOT}/mxc/LICENSE" ]]' not in layout
    gate = script[script.index("# BEGIN mxc_bundle_contract_gate") : script.index("# END mxc_bundle_contract_gate")]
    assert "import mxc_gates" in gate
    assert "mxc_gates.is_macho_file" in gate
    assert "struct.unpack" not in gate

    installer = (REPO_ROOT / "scripts" / "macos" / "install.sh").read_text(encoding="utf-8")
    assert 'MXC_DIR="$APP/Contents/Resources/bundle/mxc"' in installer
    assert '"$MXC_DIR/mxc-exec-mac"' in installer
    assert '"$MXC_DIR/LICENSE"' in installer
    assert 'codesign --verify --strict "$MXC_DIR/mxc-exec-mac"' in installer


def test_macos_build_native_bundle_contract_gate_runs_and_rejects_an_elf_asset(tmp_path: Path) -> None:
    """Execute the embedded mxc_bundle_contract_gate against a fake bundle."""
    script = (REPO_ROOT / "scripts" / "macos" / "build-native-bundle.sh").read_text(encoding="utf-8")
    gate = script[script.index("# BEGIN mxc_bundle_contract_gate") : script.index("# END mxc_bundle_contract_gate")]
    python_code = gate.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    bundle = tmp_path / "bundle"
    mxc_dir = bundle / "mxc"
    mxc_dir.mkdir(parents=True)
    macho = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + b"\x00" * 8
    (mxc_dir / "mxc-exec-mac").write_bytes(macho)
    (mxc_dir / "unix-test-proxy").write_bytes(macho)
    (mxc_dir / "libmxc_ffi.dylib").write_bytes(macho)
    (mxc_dir / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    build_info = {
        "platform": "macos-arm64",
        "executor": "mxc-exec-mac",
        "assets": [{"name": name} for name in ("mxc-exec-mac", "unix-test-proxy", "libmxc_ffi.dylib")],
    }
    (mxc_dir / "build-info.json").write_text(json.dumps(build_info), encoding="utf-8")
    if os.name != "win32":
        for name in ("mxc-exec-mac", "unix-test-proxy"):
            (mxc_dir / name).chmod(0o755)
    driver = tmp_path / "mxc_gate_driver.py"
    driver.write_text(python_code, encoding="utf-8")
    env = {
        **os.environ,
        "FARNA_CONTROL_INSTALL_ROOT": str(bundle),
        "PYTHONPATH": str(REPO_ROOT / "backend" / "src"),
    }
    env.pop("FARNA_CONTROL_MXC_EXECUTOR", None)
    result = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a test-extracted gate
        [sys.executable, str(driver), str(bundle), "FARNA_CONTROL_INSTALL_ROOT", str(SCRIPTS_DIR)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "MXC bundle contract:" in result.stdout

    # A wrong-OS (ELF) asset must fail the gate before signing.
    (mxc_dir / "libmxc_ffi.dylib").write_bytes(b"\x7fELF not a mach-o")
    failed = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a test-extracted gate
        [sys.executable, str(driver), str(bundle), "FARNA_CONTROL_INSTALL_ROOT", str(SCRIPTS_DIR)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=env,
    )
    assert failed.returncode != 0
    assert "is not a Mach-O file" in failed.stderr


def test_windows_launcher_exports_the_install_root() -> None:
    launcher_path = next((REPO_ROOT / "scripts" / "windows").glob("*-launcher.c"))
    source = launcher_path.read_text(encoding="utf-8")
    assert 'L"FARNA_CONTROL_INSTALL_ROOT", bundle_root)' in source
    windows_payload = (REPO_ROOT / "scripts" / "windows" / "check_windows_bundle_payload.py").read_text(encoding="utf-8")
    assert "def _check_mxc" in windows_payload
    assert "mxc_gates.verify_platform_directory" in windows_payload
    assert "MXC_REQUIRED_FILES" not in windows_payload
    build_launcher = (REPO_ROOT / "scripts" / "windows" / "build-launcher.ps1").read_text(encoding="utf-8")
    assert "Invoke-MxcStageVerifier" in build_launcher
    assert "mxc_bundle_stage.py" in build_launcher
    assert "winhttp-proxy-shim.exe" not in build_launcher


def test_windows_installer_requires_and_signs_the_mxc_binaries() -> None:
    iss_path = next((REPO_ROOT / "deploy" / "windows").glob("*.iss"))
    iss = iss_path.read_text(encoding="utf-8")
    # Minimal compile-time existence guard only; the full contract is the one
    # shared verifier, never a repeated file list in the Inno script.
    assert '#ifexist BUNDLE_DIR + "\\mxc\\build-info.json"' in iss
    for name in ("wxc-exec.exe", "wxc-host-prep.exe", "winhttp-proxy-shim.exe", "plm.exe"):
        assert f"mxc\\{name}" not in iss.split("[Setup]")[0]

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    workflow_any: dict[Any, Any] = workflow
    triggers = workflow_any.get("on", workflow_any.get(True))
    call_inputs = triggers["workflow_call"]["inputs"]
    assert "release_call" in call_inputs
    dispatch = triggers["workflow_dispatch"]["inputs"]
    assert {"version", "rc_tag", "ref", "mode", "rehearse_native_bundle"} <= set(dispatch)
    assert dispatch["rehearse_native_bundle"]["default"] is False
    assert workflow["jobs"]["version-parity"]["if"] == "${{ inputs.release_call == true }}"
    build_if = str(workflow["jobs"]["build"]["if"])
    # The release gate still requires release_call AND the version-parity proof;
    # the only other way into build is the explicit unsigned dispatch rehearsal.
    assert "inputs.release_call == true" in build_if
    assert "needs.version-parity.result == 'success'" in build_if
    assert "github.event_name == 'workflow_dispatch' && inputs.rehearse_native_bundle == true" in build_if
    assert "needs.native-artifacts-rehearsal.result == 'success'" in build_if
    assert "needs.compile-check.result == 'success'" in build_if
    rehearsal = workflow["jobs"]["native-artifacts-rehearsal"]
    assert rehearsal["uses"] == "./.github/workflows/windows-artifacts.yml"
    assert "github.event_name == 'workflow_dispatch' && inputs.rehearse_native_bundle == true" in str(rehearsal["if"])
    assert rehearsal["with"]["require_runner_image_pin"] is False
    assert "inputs.release_call == true" in workflow["jobs"]["sign"]["if"]
    release = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "release-unified.yml").read_text(encoding="utf-8"))
    windows_call = next(job for job in release["jobs"].values() if isinstance(job, dict) and job.get("uses") == "./.github/workflows/windows-installer.yml")
    assert windows_call["with"]["release_call"] is True

    build = workflow["jobs"]["build"]
    steps = build["steps"]
    names = [step.get("name") for step in steps]
    assert "Stage MXC executables for signing" in names
    assert "Sign MXC executor binaries with Azure Trusted Signing" in names
    assert "Install and verify the signed MXC executor binaries" in names
    assert "Re-verify the signed Windows bundle contract" in names
    assert "Smoke the signed bundled MXC executor" in names
    stage_for_signing = next(step for step in steps if step.get("name") == "Stage MXC executables for signing")
    # Major 1: each copied-out binary's SHA-256 is verified against the pre-sign
    # manifest BEFORE it is handed to the signer.
    assert "Get-FileHash -Algorithm SHA256" in stage_for_signing["run"]
    assert "Get-FileHash -Algorithm SHA256 -LiteralPath $target" in stage_for_signing["run"]
    assert "does not match the pre-sign manifest" in stage_for_signing["run"]
    assert "refusing to hand it to the signer" in stage_for_signing["run"]
    assert names.index("Stage MXC executables for signing") < names.index("Sign MXC executor binaries with Azure Trusted Signing")
    sign_step = next(step for step in steps if step.get("name") == "Sign MXC executor binaries with Azure Trusted Signing")
    assert str(sign_step.get("uses", "")).startswith("Azure/trusted-signing-action@")
    assert sign_step["with"]["files-folder"] == r"${{ runner.temp }}\\mxc-signing"
    install_step = next(step for step in steps if step.get("name") == "Install and verify the signed MXC executor binaries")
    assert "Get-AuthenticodeSignature" in install_step["run"]
    assert "Status -ne 'Valid'" in install_step["run"]
    # Signed bytes change: manifests are refreshed from the signed tree and
    # verified there, the verified signed-asset set is passed explicitly, and
    # the payload manifest is regenerated.
    assert "refresh-after-sign" in install_step["run"]
    assert "--signed-assets $signedAssets" in install_step["run"]
    assert "$signedAssets = ($mxcExecutables -join ',')" in install_step["run"]
    assert "manifest.json" in install_step["run"]
    assert "winhttp-proxy-shim.exe" not in install_step["run"]
    assert names.index("Stage MXC executables for signing") < names.index("Compile Windows installer")
    assert names.index("Install and verify the signed MXC executor binaries") < names.index("Re-verify the signed Windows bundle contract") < names.index("Compile Windows installer")
    stage_step = next(step for step in steps if step.get("name") == "Stage native Windows payload")
    assert "-MxcSource (Join-Path $payload 'mxc')" in stage_step["run"]
    assert "payloadManifest.mxc" in stage_step["run"]
    assert "Validate the staged launcher and MXC bundle contract" in names
    # The dispatch rehearsal runs the staging/verify/smoke steps; signing-only
    # steps stay gated on a real (non-dry-run) build.
    for name in ("Download native Windows payload", "Stage native Windows payload", "Validate the staged launcher and MXC bundle contract", "Stage MXC executables for signing", "Re-verify the signed Windows bundle contract", "Smoke the signed bundled MXC executor"):
        step_if = next(step for step in steps if step.get("name") == name)["if"]
        assert step_if == "${{ inputs.mode != 'dry-run' || env.REHEARSE_NATIVE_BUNDLE == 'true' }}", name
    for name in ("Install and verify the signed MXC executor binaries", "Compile Windows installer"):
        step_if = next(step for step in steps if step.get("name") == name)["if"]
        assert step_if == "${{ inputs.mode != 'dry-run' }}", name
    for step in steps:
        assert "--allow-unsupported" not in str(step.get("run", ""))


def test_windows_release_workflow_keeps_release_gate_and_signed_manifest_order() -> None:
    """The release-only gate and post-sign payload identity must stay explicit."""
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    release_call = triggers["workflow_call"]["inputs"]["release_call"]
    assert release_call["type"] == "boolean"
    assert release_call["default"] is False

    version_parity_if = workflow["jobs"]["version-parity"]["if"]
    assert version_parity_if == "${{ inputs.release_call == true }}"
    assert "github.event_name == 'workflow_call'" not in version_parity_if

    install_step = next(step for step in workflow["jobs"]["build"]["steps"] if step.get("name") == "Install and verify the signed MXC executor binaries")
    install_run = install_step["run"]
    refresh = install_run.index("refresh-after-sign")
    payload_manifest = install_run.index("$payloadManifest = Get-Content")
    payload_update = install_run.index("$payloadManifest | Add-Member")
    payload_write = install_run.index("ConvertTo-Json -Depth 10 | Set-Content")
    assert refresh < payload_manifest < payload_update < payload_write
    assert "--signed-assets $signedAssets" in install_run
    # The payload manifest lives in the extracted payload, not the restaged
    # bundle, and is updated in place (never copied onto itself).
    assert "$manifestPath = Join-Path $env:RUNNER_TEMP 'windows-native-payload\\manifest.json'" in install_run
    assert "Join-Path $env:BUNDLE_DIR 'manifest.json'" not in install_run
    assert "Copy-Item -LiteralPath $manifestPath" not in install_run

    reverify_step = next(step for step in workflow["jobs"]["build"]["steps"] if step.get("name") == "Re-verify the signed Windows bundle contract")
    reverify_run = reverify_step["run"]
    for env_line in ("$env:PYTHONHOME = Join-Path $stage 'runtime/python'", "$env:PYTHONPATH = (@(", "Join-Path $stage 'backend/src'", "Join-Path $stage 'runtime/python/Lib/site-packages'", "Join-Path $stage 'runtime/Lib'"):
        assert env_line in reverify_run
    assert "$env:PYTHONHOME = $savedPythonHome" in reverify_run
    assert "$env:PYTHONPATH = $savedPythonPath" in reverify_run
    assert "finally {" in reverify_run


def test_bundle_workflows_call_the_reusable_mxc_build_and_shared_helpers() -> None:
    mxc_workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "mxc-build.yml").read_text(encoding="utf-8"))
    triggers = mxc_workflow.get("on", mxc_workflow.get(True))
    call_inputs = triggers["workflow_call"]["inputs"]
    assert "platforms" in call_inputs
    assert "ref" in call_inputs
    assert "artefacts" in triggers["workflow_call"]["outputs"]

    bundle_workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "bundle-release.yml").read_text(encoding="utf-8"))
    mxc_job = bundle_workflow["jobs"]["mxc"]
    assert mxc_job["uses"] == "./.github/workflows/mxc-build.yml"
    assert "linux-x64" in str(mxc_job)
    bundle_job = bundle_workflow["jobs"]["bundle"]
    assert "mxc" in bundle_job["needs"]
    run_text = "\n".join(str(step.get("run", "")) for step in bundle_job["steps"])
    assert "scripts/mxc_bundle_stage.py stage" in run_text
    assert "scripts/mxc_bundle_smoke.py" in run_text
    assert "mxc-${{ matrix.mxc_platform }}" in json.dumps(bundle_workflow)
    assert "find . -type f ! -path './SHA256SUMS'" in run_text

    macos_text = (REPO_ROOT / ".github" / "workflows" / "macos-installer.yml").read_text(encoding="utf-8")
    macos_workflow = yaml.safe_load(macos_text)
    assert macos_workflow["jobs"]["mxc"]["uses"] == "./.github/workflows/mxc-build.yml"
    assert "mxc_platform" in macos_workflow["jobs"]["normalize-inputs"]["outputs"]
    macos_build_steps = macos_workflow["jobs"]["build"]["steps"]
    build_tools_step = next(step for step in macos_build_steps if step.get("name") == "Install build tools")
    # Major 2: the contract-only dry-run runs shellcheck in "Validate workflow
    # contract" (run 49947585106 died `shellcheck: command not found`), so the
    # tool-install step must not be gated on the native build.
    assert "if" not in build_tools_step or not str(build_tools_step["if"]).strip()
    macos_step_names = [step.get("name") for step in macos_build_steps]
    assert macos_step_names.index("Install build tools") < macos_step_names.index("Validate workflow contract")
    assert "shellcheck scripts/macos/build-native-bundle.sh" in next(step["run"] for step in macos_build_steps if step.get("name") == "Validate workflow contract")
    macos_run = "\n".join(str(step.get("run", "")) for step in macos_build_steps)
    assert "scripts/mxc_bundle_smoke.py" in macos_run
    assert "mxc-artefact/$MXC_PLATFORM" in macos_run
    # FAR-3318 Major 1: the pre-sign manifest is verified BEFORE any binary is
    # handed to codesign; each signed MXC asset is verified with
    # `codesign --verify --strict`, the verified unit list is passed explicitly
    # to refresh, and only then are the manifests refreshed and the app resealed.
    signing_run = next(str(step.get("run", "")) for step in macos_build_steps if step.get("name") == "Sign, notarize and smoke-test native installer")
    assert "run_pre_smoke mxc_pre_sign_verify python3 scripts/mxc_bundle_stage.py verify" in signing_run
    assert signing_run.index("mxc_pre_sign_verify") < signing_run.index("run_pre_smoke nested_binary_discovery")
    assert signing_run.index("mxc_pre_sign_verify") < signing_run.index("nested_binary_${binary_index}")
    assert "MXC_SIGNED_ASSETS=" in signing_run
    assert 'codesign --verify --strict --verbose=2 "$MXC_SIGNED_DIR/$mxc_asset"' in signing_run
    assert signing_run.index("mxc_signed_verify_") < signing_run.index("mxc_post_sign_refresh")
    assert '--signed-assets "$MXC_SIGNED_ASSETS"' in signing_run
    assert "scripts/mxc_gates.py refresh-after-sign" in signing_run
    assert signing_run.index("app_codesign codesign_with_timestamp_retry") < signing_run.index("mxc_post_sign_refresh")
    assert signing_run.index("mxc_post_sign_refresh") < signing_run.index("app_codesign_reseal")
    assert signing_run.index("app_codesign_reseal") < signing_run.index("app_codesign_verify")

    windows_workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-artifacts.yml").read_text(encoding="utf-8"))
    assert windows_workflow["jobs"]["mxc"]["uses"] == "./.github/workflows/mxc-build.yml"
    windows_run = "\n".join(str(step.get("run", "")) for step in windows_workflow["jobs"]["download-and-verify"]["steps"])
    assert "scripts/mxc_bundle_stage.py stage" in windows_run
    assert "scripts/mxc_bundle_smoke.py" in windows_run
    assert "-MxcSource $mxcStaged" in windows_run
    assert "mxc-windows-x64" in json.dumps(windows_workflow)


def test_macos_macho_inventory_selects_the_bundled_mxc_tree(tmp_path: Path) -> None:
    """The macos signer/audit consumes macho-inventory discover; it must include mxc."""
    bash = _bash_executable()
    if bash is None:
        pytest.skip("bash is required to execute macho-inventory.sh")
    app = tmp_path / "FarnaControl.app"
    mxc_dir = app / "Contents" / "Resources" / "bundle" / "mxc"
    mxc_dir.mkdir(parents=True)
    (app / "Contents" / "MacOS").mkdir(parents=True)
    macho = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + b"\x00" * 24
    (app / "Contents" / "MacOS" / "FarnaControl").write_bytes(macho)
    (mxc_dir / "mxc-exec-mac").write_bytes(macho)
    (mxc_dir / "libmxc_ffi.dylib").write_bytes(macho)
    (mxc_dir / "LICENSE").write_text("MIT License\n", encoding="utf-8")

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    python_stub = stub_bin / "python3"
    python_stub.write_text("#!/usr/bin/env bash\nexec " + _shlex_quote(Path(sys.executable).as_posix()) + ' "$@"\n', encoding="utf-8")
    python_stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub_bin.as_posix()}:{os.environ.get('PATH', '')}"}
    result = subprocess.run(  # noqa: S603 - fixed bash executable and repository-owned script
        [bash, "--noprofile", "--norc", str((REPO_ROOT / "scripts" / "macos" / "macho-inventory.sh").as_posix()), "discover", app.as_posix()],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    listed = set(result.stdout.splitlines())
    assert f"{app.as_posix()}/Contents/Resources/bundle/mxc/mxc-exec-mac" in listed
    assert f"{app.as_posix()}/Contents/Resources/bundle/mxc/libmxc_ffi.dylib" in listed


def test_staged_artefact_rejects_an_unlisted_extra_file(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    (artefact / "unlisted.bin").write_bytes(b"extra")
    result = _run_script(
        STAGE_SCRIPT,
        "verify",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(artefact),
    )
    assert result.returncode == 1
    assert "unexpected file" in result.stderr
    assert "unlisted.bin" in result.stderr


def test_sha256sums_rejects_absolute_and_parent_traversal_paths(tmp_path: Path) -> None:
    for unsafe in ("../escape", "/etc/passwd", "C:/windows/system32", "nested/../../escape"):
        artefact = _stage_artefact(tmp_path / unsafe.replace("/", "_").replace(":", "_"), "linux-x64")
        sums = artefact / "SHA256SUMS"
        sums.write_text(sums.read_text(encoding="utf-8") + f"{'0' * 64}  {unsafe}\n", encoding="utf-8")
        result = _run_script(
            STAGE_SCRIPT,
            "verify",
            "--pin",
            str(SHIPPED_PIN_PATH),
            "--platform",
            "linux-x64",
            "--directory",
            str(artefact),
        )
        assert result.returncode == 1, unsafe
        assert "unsafe path" in result.stderr, unsafe


def test_stage_copies_only_the_verified_file_set_and_drops_evidence_logs(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    (artefact / "build.log").write_text("cargo build log\n", encoding="utf-8")
    (artefact / "runner.txt").write_text("runner image\n", encoding="utf-8")
    destination = tmp_path / "bundle" / "mxc"
    result = _run_script(
        STAGE_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--artifact-dir",
        str(artefact),
        "--destination",
        str(destination),
    )
    assert result.returncode == 0, result.stderr
    assert (destination / "lxc-exec").is_file()
    assert not (destination / "build.log").exists()
    assert not (destination / "runner.txt").exists()
    verified = _run_script(
        STAGE_SCRIPT,
        "verify",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(destination),
    )
    assert verified.returncode == 0, verified.stderr


def test_stage_tolerates_cargo_symlinks_outside_the_scanned_artefact(tmp_path: Path) -> None:
    """macOS cargo leaves .dSYM symlinks in the target tree; staging must not fail."""
    platform = _platform("linux-x64")
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    for asset in platform["assets"]:
        (release_dir / asset).write_bytes(b"\x7fELF fixture " + asset.encode())
    provider_root = tmp_path / "target"
    _provider_def(provider_root)
    target_dir = tmp_path / "elsewhere"
    target_dir.mkdir()
    link_paths = [
        provider_root / "x86_64-unknown-linux-gnu" / "release" / "lib.dylib.dSYM" / "link",
        release_dir / "build" / "crate-out" / "symlink",
    ]
    for link in link_paths:
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target_dir, target_is_directory=True)
        except OSError:
            pytest.skip("this host cannot create directory symlinks")
    out_dir = tmp_path / "artefact"
    result = _run_script(
        GATES_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--from",
        str(release_dir),
        "--source-root",
        str(_source_root(tmp_path / "source")),
        "--provider-def-root",
        str(provider_root),
        "--out",
        str(out_dir),
    )
    assert result.returncode == 0, result.stderr
    assert (out_dir / platform["executor"]).is_file()


def test_stage_records_the_true_build_source_commit_and_ref(tmp_path: Path) -> None:
    platform = _platform("linux-x64")
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    for asset in platform["assets"]:
        (release_dir / asset).write_bytes(b"\x7fELF fixture " + asset.encode())
    provider_root = tmp_path / "target"
    _provider_def(provider_root)
    out_dir = tmp_path / "artefact"
    result = _run_script(
        GATES_SCRIPT,
        "stage",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--from",
        str(release_dir),
        "--source-root",
        str(_source_root(tmp_path / "source")),
        "--provider-def-root",
        str(provider_root),
        "--source-commit",
        "a" * 40,
        "--source-ref",
        "refs/tags/bundle-v9.9.9",
        "--out",
        str(out_dir),
    )
    assert result.returncode == 0, result.stderr
    manifest = json.loads((out_dir / "build-info.json").read_text(encoding="utf-8"))
    assert manifest["build_source"] == {
        "repository": "farnalabs/farna-control",
        "commit": "a" * 40,
        "ref": "refs/tags/bundle-v9.9.9",
    }


def _load_gates_module() -> Any:
    loader = SourceFileLoader("mxc_gates_refresh_test_module", str(GATES_SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def test_refresh_after_sign_records_both_digest_sets_and_reverifies(tmp_path: Path) -> None:
    """A legitimate signing transformation (bytes change + proof via the seam) refreshes."""
    gates = _load_gates_module()
    pin = gates.load_pin(SHIPPED_PIN_PATH)
    platform = gates.platform_by_id(pin, "linux-x64")
    artefact = _stage_artefact(tmp_path, "linux-x64")
    manifest_before = json.loads((artefact / "build-info.json").read_text(encoding="utf-8"))
    pre_sign = {record["name"]: record["sha256"] for record in manifest_before["assets"]}
    executor = artefact / platform["executor"]
    signed_bytes = executor.read_bytes() + b"SIGNED-BYTES"
    executor.write_bytes(signed_bytes)

    proof_calls: list[tuple[str, str]] = []

    def simulated_signing_proof(path: Path, method: str) -> list[str]:
        proof_calls.append((path.name, method))
        return []

    manifest = gates.refresh_platform_directory(
        pin,
        platform,
        artefact,
        method="macos-codesign",
        signed_assets=[platform["executor"]],
        proof_verifier=simulated_signing_proof,
    )
    assert proof_calls == [(platform["executor"], "macos-codesign")]
    signing = manifest["signing"]
    assert signing["method"] == "macos-codesign"
    assert signing["signed_assets"] == [platform["executor"]]
    assert signing["post_sign_verified"] is True
    assert signing["pre_sign_sha256"][platform["executor"]] == pre_sign[platform["executor"]]
    assert signing["signed_sha256"][platform["executor"]] == hashlib.sha256(signed_bytes).hexdigest()
    record = next(entry for entry in manifest["assets"] if entry["name"] == platform["executor"])
    assert record["sha256"] == hashlib.sha256(signed_bytes).hexdigest()
    assert record["pre_sign_sha256"] == pre_sign[platform["executor"]]
    sums = (artefact / "SHA256SUMS").read_text(encoding="utf-8")
    assert f"{hashlib.sha256(signed_bytes).hexdigest()}  {platform['executor']}" in sums
    # Non-signed assets kept their pre-sign digest and are not claimed as signed.
    other = next(name for name in platform["assets"] if name != platform["executor"])
    other_record = next(entry for entry in manifest["assets"] if entry["name"] == other)
    assert other_record["sha256"] == pre_sign[other]
    assert other_record["pre_sign_sha256"] == pre_sign[other]
    assert other not in signing["signed_assets"]
    # The pre-sign gate evidence is preserved.
    assert manifest["gates"] == manifest_before["gates"]

    # The refreshed tree passes the ordinary verifier again.
    verified = _run_script(
        STAGE_SCRIPT,
        "verify",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(artefact),
    )
    assert verified.returncode == 0, verified.stderr


def test_refresh_after_sign_refuses_a_pre_sign_manifest_mismatch(tmp_path: Path) -> None:
    artefact = _stage_artefact(tmp_path, "linux-x64")
    sums = artefact / "SHA256SUMS"
    lines = sums.read_text(encoding="utf-8").splitlines()
    lines[0] = f"{'f' * 64}  {lines[0].split('  ', 1)[1]}"
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _run_script(
        GATES_SCRIPT,
        "refresh-after-sign",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(artefact),
        "--method",
        "macos-codesign",
        "--signed-assets",
        "lxc-exec",
    )
    assert result.returncode == 1
    assert "does not match" in result.stderr


def test_refresh_after_sign_refuses_a_changed_non_signed_file(tmp_path: Path) -> None:
    """Tampering a non-signed file (LICENSE) after staging must FAIL, never be re-digested."""
    artefact = _stage_artefact(tmp_path, "linux-x64")
    executor = artefact / "lxc-exec"
    executor.write_bytes(executor.read_bytes() + b"SIGNED-BYTES")
    licence = artefact / "LICENSE"
    licence.write_bytes(licence.read_bytes() + b"tampered")
    sums_before = (artefact / "SHA256SUMS").read_text(encoding="utf-8")
    info_before = (artefact / "build-info.json").read_text(encoding="utf-8")

    result = _run_script(
        GATES_SCRIPT,
        "refresh-after-sign",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(artefact),
        "--method",
        "macos-codesign",
        "--signed-assets",
        "lxc-exec",
    )
    assert result.returncode == 1
    assert "LICENSE" in result.stderr
    assert "not a declared signed asset" in result.stderr
    # Nothing was rewritten: the tampered digest was not laundered into either manifest.
    assert (artefact / "SHA256SUMS").read_text(encoding="utf-8") == sums_before
    assert (artefact / "build-info.json").read_text(encoding="utf-8") == info_before


def test_refresh_after_sign_refuses_a_changed_signed_asset_without_proof(tmp_path: Path) -> None:
    """Changing a declared signed asset without a valid signature proof fails."""
    artefact = _stage_artefact(tmp_path, "windows-x64")
    executor = artefact / "wxc-exec.exe"
    executor.write_bytes(executor.read_bytes() + b"UNSIGNED-TAMPER")
    result = _run_script(
        GATES_SCRIPT,
        "refresh-after-sign",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "windows-x64",
        "--directory",
        str(artefact),
        "--method",
        "azure-trusted-signing",
        "--signed-assets",
        "wxc-exec.exe",
    )
    assert result.returncode == 1
    assert "wxc-exec.exe" in result.stderr
    assert "signature" in result.stderr.lower()


def test_refresh_after_sign_refuses_an_unknown_signing_method(tmp_path: Path) -> None:
    """A signing method with no verifier fails closed instead of trusting the claim."""
    artefact = _stage_artefact(tmp_path, "linux-x64")
    executor = artefact / "lxc-exec"
    executor.write_bytes(executor.read_bytes() + b"UNCHANGED-PROOF-CLAIM")
    result = _run_script(
        GATES_SCRIPT,
        "refresh-after-sign",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(artefact),
        "--method",
        "test-signing",
        "--signed-assets",
        "lxc-exec",
    )
    assert result.returncode == 1
    assert "no signature verifier" in result.stderr


def test_refresh_after_sign_refuses_a_rejected_proof_without_rewriting(tmp_path: Path) -> None:
    """A rejected proof leaves both manifests byte-identical (no rewrite happened)."""
    gates = _load_gates_module()
    pin = gates.load_pin(SHIPPED_PIN_PATH)
    platform = gates.platform_by_id(pin, "linux-x64")
    artefact = _stage_artefact(tmp_path, "linux-x64")
    executor = artefact / platform["executor"]
    executor.write_bytes(executor.read_bytes() + b"TAMPERED")
    sums_before = (artefact / "SHA256SUMS").read_bytes()
    info_before = (artefact / "build-info.json").read_bytes()

    def reject(path: Path, method: str) -> list[str]:
        return [f"{path}: simulated signature proof rejected for {method}"]

    with pytest.raises(gates.GateFailedError) as failure:
        gates.refresh_platform_directory(
            pin,
            platform,
            artefact,
            method="macos-codesign",
            signed_assets=[platform["executor"]],
            proof_verifier=reject,
        )
    assert "simulated signature proof rejected" in str(failure.value)
    assert (artefact / "SHA256SUMS").read_bytes() == sums_before
    assert (artefact / "build-info.json").read_bytes() == info_before


def test_refresh_after_sign_refuses_a_tampered_manifest_digest(tmp_path: Path) -> None:
    """A manifest asset digest that no longer matches SHA256SUMS is a pre-sign mismatch."""
    artefact = _stage_artefact(tmp_path, "linux-x64")
    manifest_path = artefact / "build-info.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    record = next(entry for entry in manifest["assets"] if entry["name"] == "lxc-exec")
    record["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = _run_script(
        GATES_SCRIPT,
        "refresh-after-sign",
        "--pin",
        str(SHIPPED_PIN_PATH),
        "--platform",
        "linux-x64",
        "--directory",
        str(artefact),
        "--method",
        "macos-codesign",
        "--signed-assets",
        "lxc-exec",
    )
    assert result.returncode == 1
    assert "does not match the manifest record" in result.stderr


def test_is_macho_file_accepts_thin_and_fat_headers_and_rejects_elf(tmp_path: Path) -> None:
    loader = SourceFileLoader("mxc_gates_macho_test", str(GATES_SCRIPT))
    gates = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(gates)
    thin = tmp_path / "thin"
    thin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 8)
    fat = tmp_path / "fat"
    fat.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x02" + b"\x00" * 8)
    elf = tmp_path / "elf"
    elf.write_bytes(b"\x7fELF" + b"\x00" * 8)
    bad_fat = tmp_path / "bad-fat"
    bad_fat.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x00")
    assert gates.is_macho_file(thin) is True
    assert gates.is_macho_file(fat) is True
    assert gates.is_macho_file(elf) is False
    assert gates.is_macho_file(bad_fat) is False


def test_macos_bundle_layout_block_actually_stages_the_artefact(tmp_path: Path) -> None:
    """Execute the embedded mxc_bundle_layout block (not just string-match it)."""
    bash = _bash_executable()
    if bash is None:
        pytest.skip("bash is required to execute the macOS bundle layout block")
    script = (REPO_ROOT / "scripts" / "macos" / "build-native-bundle.sh").read_text(encoding="utf-8")
    layout = script[script.index("# BEGIN mxc_bundle_layout") : script.index("# END mxc_bundle_layout")]
    artefact = _stage_artefact(tmp_path, "macos-arm64")
    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    python_stub = stub_bin / "python3"
    python_stub.write_text("#!/usr/bin/env bash\nexec " + _shlex_quote(Path(sys.executable).as_posix()) + ' "$@"\n', encoding="utf-8")
    python_stub.chmod(0o755)
    driver = tmp_path / "mxc_layout_driver.sh"
    driver.write_text(
        f"#!/usr/bin/env bash\nset -euo pipefail\nROOT_DIR={_shlex_quote(REPO_ROOT.as_posix())}\nBUNDLE_ROOT={_shlex_quote(bundle_root.as_posix())}\nMXC_ARTIFACT_DIR={_shlex_quote(artefact.as_posix())}\nMXC_PLATFORM=macos-arm64\n" + layout + "\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PATH": f"{stub_bin.as_posix()}:{os.environ.get('PATH', '')}"}
    result = subprocess.run(  # noqa: S603 - fixed bash executable and a repository-owned script block
        [bash, "--noprofile", "--norc", driver.as_posix()],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    staged = bundle_root / "mxc"
    assert (staged / "mxc-exec-mac").is_file()
    assert (staged / "LICENSE").is_file()
    assert (staged / "SHA256SUMS").is_file()
    assert (staged / "build-info.json").is_file()

    # A missing artefact argument fails closed (exit 2) with an actionable error.
    missing_driver = tmp_path / "mxc_layout_missing.sh"
    missing_driver.write_text(
        f"#!/usr/bin/env bash\nset -euo pipefail\nROOT_DIR={_shlex_quote(REPO_ROOT.as_posix())}\nBUNDLE_ROOT={_shlex_quote(bundle_root.as_posix())}\nMXC_ARTIFACT_DIR=''\nMXC_PLATFORM=macos-arm64\n" + layout + "\n",
        encoding="utf-8",
    )
    missing = subprocess.run(  # noqa: S603 - fixed bash executable and a repository-owned script block
        [bash, "--noprofile", "--norc", missing_driver.as_posix()],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=env,
    )
    assert missing.returncode == 2
    assert "pinned MXC artefact directory is required" in missing.stderr


def test_mxc_build_attestation_and_concurrency_are_safe_for_callers() -> None:
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "mxc-build.yml").read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    concurrency = workflow["concurrency"]
    assert "github.run_id" in concurrency["group"]
    assert "inputs.platforms" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False
    # Provenance only when the checked-out commit is the run's source commit.
    assert 'checked_out="$(git rev-parse HEAD)"' in workflow_text
    assert 'if [ "${checked_out}" = "${GITHUB_SHA}" ]' in workflow_text
    assert "steps.source.outputs.attest == 'true'" in workflow_text
    assert "--source-commit" in workflow_text
    assert "--source-ref" in workflow_text
    build_start = workflow_text.index("\n  build:")
    artefacts_start = workflow_text.index("\n  artefacts:", build_start)
    build_job_text = workflow_text[build_start:artefacts_start]
    attest_step = build_job_text[build_job_text.index("name: Attest build provenance for the built files") :]
    assert "actions/attest-build-provenance@" in attest_step
    assert "github.event_name != 'pull_request' && steps.source.outputs.attest == 'true'" in attest_step
    assert "Record that build-provenance attestation was skipped" in build_job_text
    artefacts_job_text = workflow_text[artefacts_start:]
    verify_step = artefacts_job_text[artefacts_job_text.index("name: Verify build-provenance attestations for every artefact file") :]
    assert "steps.source.outputs.attest == 'true'" in verify_step
    assert "--signer-workflow" in verify_step
    assert "--source-digest" in verify_step
    assert "--source-ref" in verify_step


def test_mxc_docs_record_the_bundle_integration_and_host_prep() -> None:
    readme = (REPO_ROOT / "deploy" / "mxc" / "README.md").read_text(encoding="utf-8")
    assert "Bundle integration follow-ups" not in readme
    assert "scripts/mxc_bundle_stage.py" in readme
    assert "scripts/mxc_bundle_smoke.py" in readme
    assert "<install_root>/mxc/" in readme
    assert "wxc-host-prep.exe prepare-system-drive" in readme
    assert "wxc-host-prep.exe prepare-null-device" in readme
    assert "Azure Trusted Signing" in " ".join(readme.split())

    windows_doc = (REPO_ROOT / "deploy" / "windows" / "BUNDLE-BUILD.md").read_text(encoding="utf-8")
    assert "mxc/" in windows_doc
    assert "wxc-exec.exe" in windows_doc
    assert "wxc-host-prep.exe prepare-system-drive" in windows_doc
    assert "wxc-host-prep.exe prepare-null-device" in windows_doc
    assert "Azure Trusted Signing" in windows_doc
    installer_info = (REPO_ROOT / "deploy" / "windows" / "INSTALLER-INFO.txt").read_text(encoding="utf-8")
    assert "wxc-host-prep.exe prepare-system-drive" in installer_info
    assert "wxc-host-prep.exe prepare-null-device" in installer_info


def _shlex_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _bash_executable() -> str | None:
    if os.name == "nt":
        for candidate in (Path(r"C:\Program Files\Git\bin\bash.exe"), Path(r"C:\Program Files (x86)\Git\bin\bash.exe")):
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("bash")
    if found is None:
        return None
    if "system32" in found.lower():
        return None
    return found
