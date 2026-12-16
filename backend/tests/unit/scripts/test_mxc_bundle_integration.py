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
    if sys.platform != "win32":
        assert executor_path.stat().st_mode & stat.S_IXUSR

    monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
    from farna.core.runtime_provider.process_sandbox import resolve_mxc_executor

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
    assert module._looks_like_unsupported_backend("bubblewrap", "no usable bubblewrap containment backend")
    assert not module._looks_like_unsupported_backend("seatbelt", "execution probe failed")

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
        module.resolve_bundled_executor(SHIPPED_PIN, platform, install_root)


def test_smoke_classifies_an_unsupported_host_only_when_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module = _load_smoke_module()
    platform = _platform("linux-x64")
    install_root = tmp_path / "install-root"
    mxc_dir = install_root / "mxc"
    mxc_dir.mkdir(parents=True)
    (mxc_dir / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    executor = mxc_dir / platform["executor"]
    executor.write_bytes(b"fixture")
    if sys.platform != "win32":
        executor.chmod(0o755)
    monkeypatch.setattr(module, "resolve_bundled_executor", lambda pin, entry, root: str(executor))
    probe_error = module.mxc_request.shared.ProbeError("The OS-sandbox executor 'x' reported no usable bubblewrap containment backend (available: ['lxc']).")
    monkeypatch.setattr(module.mxc_request, "run_probe_for_platform", lambda *args, **kwargs: (_ for _ in ()).throw(probe_error))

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
    assert "install_mxc_tree" in source
    assert '[[ -x "${destination}/${MXC_EXECUTOR_NAME}" ]]' in source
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
    assert '[[ -x "${BUNDLE_ROOT}/mxc/mxc-exec-mac" ]]' in script
    assert '[[ -s "${BUNDLE_ROOT}/mxc/LICENSE" ]]' in script
    assert "mxc_bundle_contract_gate" in script
    assert 'bundle / "mxc" / "mxc-exec-mac"' in script

    installer = (REPO_ROOT / "scripts" / "macos" / "install.sh").read_text(encoding="utf-8")
    assert 'MXC_DIR="$APP/Contents/Resources/bundle/mxc"' in installer
    assert '"$MXC_DIR/mxc-exec-mac"' in installer
    assert '"$MXC_DIR/LICENSE"' in installer


def test_windows_launcher_exports_the_install_root() -> None:
    source = (REPO_ROOT / "scripts" / "windows" / "modulo-launcher.c").read_text(encoding="utf-8")
    assert 'L"FARNA_CONTROL_INSTALL_ROOT", bundle_root)' in source
    windows_payload = (REPO_ROOT / "scripts" / "windows" / "check_windows_bundle_payload.py").read_text(encoding="utf-8")
    assert "def _check_mxc" in windows_payload
    assert "mxc/{executor} is missing" in windows_payload
    assert "does not match its SHA256SUMS digest" in windows_payload


def test_windows_installer_requires_and_signs_the_mxc_binaries() -> None:
    iss = (REPO_ROOT / "deploy" / "windows" / "modulo.iss").read_text(encoding="utf-8")
    for name in ("wxc-exec.exe", "wxc-host-prep.exe", "winhttp-proxy-shim.exe", "plm.exe", "LICENSE", "SHA256SUMS", "build-info.json"):
        assert f'#ifexist BUNDLE_DIR + "\\mxc\\{name}"' in iss

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    build = workflow["jobs"]["build"]
    steps = build["steps"]
    names = [step.get("name") for step in steps]
    assert "Stage MXC executables for signing" in names
    assert "Sign MXC executor binaries with Azure Trusted Signing" in names
    assert "Install and verify the signed MXC executor binaries" in names
    assert "Smoke the signed bundled MXC executor" in names
    sign_step = next(step for step in steps if step.get("name") == "Sign MXC executor binaries with Azure Trusted Signing")
    assert str(sign_step.get("uses", "")).startswith("Azure/trusted-signing-action@")
    assert sign_step["with"]["files-folder"] == r"${{ runner.temp }}\\mxc-signing"
    install_step = next(step for step in steps if step.get("name") == "Install and verify the signed MXC executor binaries")
    assert "Get-AuthenticodeSignature" in install_step["run"]
    assert "Status -ne 'Valid'" in install_step["run"]
    assert names.index("Stage MXC executables for signing") < names.index("Compile Windows installer")
    stage_step = next(step for step in steps if step.get("name") == "Stage native Windows payload")
    assert "-MxcSource (Join-Path $payload 'mxc')" in stage_step["run"]
    assert "payloadManifest.mxc" in stage_step["run"]
    assert "Validate the staged launcher and MXC bundle contract" in names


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

    macos_workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "macos-installer.yml").read_text(encoding="utf-8"))
    assert macos_workflow["jobs"]["mxc"]["uses"] == "./.github/workflows/mxc-build.yml"
    assert "mxc_platform" in macos_workflow["jobs"]["normalize-inputs"]["outputs"]
    macos_run = "\n".join(str(step.get("run", "")) for step in macos_workflow["jobs"]["build"]["steps"])
    assert "scripts/mxc_bundle_smoke.py" in macos_run
    assert "mxc-artefact/$MXC_PLATFORM" in macos_run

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
