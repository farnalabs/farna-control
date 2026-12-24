"""Deterministic checks for the Windows bundle pins and staging contract."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest
import yaml

#: The bundled Windows launcher executable filename. The installer and the build
#: script refer to it too; the fixtures here stage it, so the name lives in one
#: place rather than repeated as a literal in every test (FAR-2556).
LAUNCHER_EXE_NAME = "modulo.exe"

#: The published runner image repository the injected reference must name.
RUNNER_OPENCODE_REPOSITORY = "ghcr.io/farnalabs/farna-control/runner-opencode"

#: Workflow steps owned by the FAR-3047 Docker-client / runner-pin wiring.
DOCKER_SYNC_STEP_NAME = "Install locked backend dependencies"
RUNNER_IMAGE_PIN_STEP_NAME = "Inject and verify the pinned Bundled Runner image reference"
STAGED_RUNTIME_STEP_NAME = "Verify staged binaries and launcher"
PACKAGE_STEP_NAME = "Create manifest and payload archive"


def resolve_powershell() -> str | None:
    """Return the path of a PowerShell interpreter this host can run, else ``None``.

    ``pwsh`` is PowerShell 7 and is what the Linux CI runner ships; ``powershell``
    is Windows PowerShell 5.1 and is the only one a stock Windows host has. Both
    can dot-source ``build-launcher.ps1``, so either is a usable interpreter -
    hardcoding one name breaks every host that does not have that particular
    binary.
    """
    for name in ("pwsh", "powershell"):
        resolved = shutil.which(name)
        if resolved is not None:
            return resolved
    return None


POWERSHELL = resolve_powershell()
requires_powershell = pytest.mark.skipif(
    POWERSHELL is None,
    reason="no PowerShell interpreter (pwsh or powershell) on PATH; build-launcher.ps1 cannot be exercised",
)


def parse_pins_file(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert re.fullmatch(r"[A-Z0-9_]+=[^=]*", line), f"invalid pin line {number}"
        key, value = line.split("=", 1)
        assert key not in pins, f"duplicate pin {key}"
        pins[key] = value
    return pins


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return Path(__file__).parents[4]


@pytest.fixture(scope="session")
def windows_pins(repo_root: Path) -> dict[str, str]:
    return parse_pins_file(repo_root / "scripts" / "bundle-versions-windows.env")


@pytest.fixture(scope="session")
def linux_pins(repo_root: Path) -> dict[str, str]:
    return parse_pins_file(repo_root / "scripts" / "bundle-versions.env")


@pytest.fixture(scope="session")
def launcher_source(repo_root: Path) -> str:
    return (repo_root / "scripts" / "windows" / "modulo-launcher.c").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def workflow_source(repo_root: Path) -> str:
    return (repo_root / ".github" / "workflows" / "windows-artifacts.yml").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def build_script_source(repo_root: Path) -> str:
    return (repo_root / "scripts" / "windows" / "build-launcher.ps1").read_text(encoding="utf-8")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def artifact_workflow_steps(workflow_source: str) -> list[dict[str, object]]:
    """Return the named steps of the artifact workflow's build job, in order."""
    document = yaml.safe_load(workflow_source)
    steps = document["jobs"]["download-and-verify"]["steps"]
    return [dict(step) for step in steps if isinstance(step, dict) and step.get("name")]


def workflow_step(workflow_source: str, step_name: str) -> dict[str, object]:
    """Return the whole step dict of a named step in the artifact workflow."""
    matches = [step for step in artifact_workflow_steps(workflow_source) if step.get("name") == step_name]
    assert len(matches) == 1, f"expected exactly one {step_name!r} step"
    return matches[0]


def workflow_step_run(workflow_source: str, step_name: str) -> str:
    """Return the ``run`` body of a named step in the artifact workflow."""
    run_body = workflow_step(workflow_source, step_name).get("run")
    assert isinstance(run_body, str), step_name
    return run_body


def stage_bundle(
    script: Path,
    stage: Path,
    python_root: Path,
    backend_source: Path,
    site_packages: Path,
    frontend_dist: Path,
    launcher: Path,
    *,
    preserve_existing: bool = False,
    version: str | None = None,
    postgres_source: Path | None = None,
    garnet_source: Path | None = None,
    mxc_source: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None
    command = [POWERSHELL, "-NoProfile", "-NonInteractive"]
    if sys.platform == "win32":
        # Execution policy is a Windows-only concept; pwsh on POSIX has none to bypass.
        command += ["-ExecutionPolicy", "Bypass"]
    invocation = f". '{script}'; Invoke-WindowsBundleStaging -StagePath '{stage}' -PythonRoot '{python_root}' -BackendSource '{backend_source}' -SitePackagesSource '{site_packages}' -FrontendDistSource '{frontend_dist}' -LauncherPath '{launcher}'"
    if version is not None:
        invocation += f" -Version '{version}'"
    if preserve_existing:
        invocation += " -PreserveExisting"
    if postgres_source is not None:
        invocation += f" -PostgresSource '{postgres_source}'"
    if garnet_source is not None:
        invocation += f" -GarnetSource '{garnet_source}'"
    if mxc_source is not None:
        invocation += f" -MxcSource '{mxc_source}'"
    command += ["-Command", invocation]
    return subprocess.run(  # noqa: S603 - resolved PowerShell runs a fixed test script with isolated temp paths
        command, capture_output=True, text=True, check=False, timeout=60
    )


def snapshot_tree(root: Path) -> dict[str, str]:
    """Map every staged file to its digest, independent of traversal order."""
    return {path.relative_to(root).as_posix(): sha256(path) for path in sorted(root.rglob("*")) if path.is_file()}


def nested_duplicate_directories(root: Path) -> list[str]:
    """Return directories that contain a same-named child directory."""
    return [directory.relative_to(root).as_posix() for directory in root.rglob("*") if directory.is_dir() and (directory / directory.name).is_dir()]


def test_pins_are_strict_and_consistent(windows_pins: dict[str, str], linux_pins: dict[str, str], workflow_source: str) -> None:
    expected = {
        "EXTERNAL_ARCHIVE_PROVENANCE_POLICY",
        "GARNET_VERSION",
        "GARNET_PROVENANCE_POLICY",
        "GARNET_SOURCE_REPO",
        "GARNET_SOURCE_COMMIT",
        "GARNET_SERVER_EXE",
        "PBS_RELEASE",
        "PBS_CPYTHON_VERSION",
        "PBS_WIN_X64_TARBALL",
        "PBS_WIN_X64_URL",
        "PBS_WIN_X64_SHA256",
        "PBS_ARCHIVE_ROOT",
        "PBS_PYTHON_EXE",
        "PG_MAJOR",
        "PG_VERSION",
        "PG_WIN_X64_ZIP_URL",
        "PG_WIN_X64_ZIP_SHA256",
        "PG_ARCHIVE_ROOT",
        "PG_SERVER_EXE",
        "PG_CTL_EXE",
        "PG_DUMP_EXE",
        "PG_ISREADY_EXE",
        "PG_PSQL_EXE",
        "INNO_SETUP_VERSION",
        "INNO_SETUP_URL",
        "INNO_SETUP_SHA256",
    }
    assert set(windows_pins) == expected
    # FAR-2323: the Windows bundle ships Garnet (Microsoft, MIT, native Windows/
    # .NET) built from pinned upstream source, replacing the MSYS2-built Valkey
    # and the earlier third-party prebuilt ZIP.
    # FAR-3126: external-release-pinned is a disclosure label only, never a
    # provenance control; Inno Setup is pinned to an exact version and digest.
    assert windows_pins["EXTERNAL_ARCHIVE_PROVENANCE_POLICY"] == "disclosure-only"
    assert windows_pins["INNO_SETUP_VERSION"] == "6.7.3"
    assert windows_pins["INNO_SETUP_URL"] == "https://github.com/jrsoftware/issrc/releases/download/is-6_7_3/innosetup-6.7.3.exe"
    assert windows_pins["INNO_SETUP_SHA256"] == "9c73c3bae7ed48d44112a0f48e66742c00090bdb5bef71d9d3c056c66e97b732"
    assert windows_pins["GARNET_VERSION"] == "v2.2.15"
    assert windows_pins["GARNET_PROVENANCE_POLICY"] == "source-built"
    assert windows_pins["GARNET_SOURCE_REPO"] == "https://github.com/microsoft/garnet.git"
    # FAR-2323 security pin: the Garnet main commit carrying the patched .NET
    # packages (System.Text.Json 11.0.1, Microsoft.Bcl.Cryptography 11.0.1);
    # the v2.2.15 tag commit fails the NuGet audit (NU1903).
    assert windows_pins["GARNET_SOURCE_COMMIT"] == "3cb3b51c8743f9d900cf9afb2870a5eee088a40f"
    assert windows_pins["GARNET_SERVER_EXE"] == "GarnetServer.exe"
    for retired in (
        "VALKEY_VERSION",
        "VALKEY_PROVENANCE_POLICY",
        "VALKEY_SOURCE_REPO",
        "VALKEY_SOURCE_COMMIT",
        "VALKEY_SERVER_EXE",
        "VALKEY_CLI_EXE",
        "VALKEY_ZIP_URL",
        "VALKEY_ZIP_SHA256",
        "VALKEY_ARCHIVE_ROOT",
        "GARNET_CLI_EXE",
    ):
        assert retired not in windows_pins, retired
    for key, value in windows_pins.items():
        if key.endswith("_SHA256"):
            assert re.fullmatch(r"[a-f0-9]{64}", value)
        if key.endswith("_URL"):
            assert value.startswith("https://")
        # Every value is interpolated into a pwsh command string, so it must fit
        # the workflow's strict charset (no quotes, whitespace, backticks, ; or $).
        assert re.fullmatch(r"[A-Za-z0-9._:/@%+-]+", value), key
    pins_step = workflow_step_run(workflow_source, "Load and validate version pins")
    assert "Unsupported characters in pin value" in pins_step
    assert windows_pins["PBS_RELEASE"] == linux_pins["PBS_RELEASE"]
    assert windows_pins["PBS_CPYTHON_VERSION"] == linux_pins["PBS_CPYTHON_VERSION"]
    assert windows_pins["PG_MAJOR"] == linux_pins["PG_MAJOR"]
    assert windows_pins["PG_VERSION"] == linux_pins["PG_VERSION"]


def test_hash_verification_uses_actual_fixture_bytes(tmp_path: Path, workflow_source: str) -> None:
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"fixture payload")
    expected = sha256(artifact)
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == expected
    artifact.write_bytes(b"tampered payload")
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() != expected

    # The digest check above is only meaningful if the workflow verifies each
    # pinned archive against the matching ``*_SHA256`` pin. Garnet is not a
    # downloaded archive: FAR-2323 builds it from a pinned source commit.
    download_step = workflow_step_run(workflow_source, "Download and verify pinned archives")
    assert "Get-FileHash -Algorithm SHA256" in download_step
    assert "if ($actual -ne $Expected.ToLowerInvariant()) { throw" in download_step
    for pin in ("PBS_WIN_X64_SHA256", "PG_WIN_X64_ZIP_SHA256"):
        assert f"steps.pins.outputs.{pin}" in download_step, pin
    assert "VALKEY_ZIP" not in download_step
    # The source build is the only producer of Garnet binaries, and it consumes
    # the pinned commit (wired through the step's env) rather than a release asset.
    build_step = workflow_step(workflow_source, "Build Garnet from pinned source and prove PING on the build output")
    build_env = build_step.get("env", {})
    assert build_env["GARNET_SOURCE_COMMIT"] == "${{ steps.pins.outputs.GARNET_SOURCE_COMMIT }}"
    assert "build-valkey.sh" not in build_step["run"]
    assert "dotnet publish" in build_step["run"]
    assert "server_sha256" in build_step["run"]


def test_offline_archive_layout_fixture(tmp_path: Path, windows_pins: dict[str, str], workflow_source: str) -> None:
    # PostgreSQL and python-build-standalone remain downloaded, pinned archives.
    # Garnet is built from source (see test_garnet_is_built_from_pinned_source).
    zip_path = tmp_path / "postgres.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(f"{windows_pins['PG_ARCHIVE_ROOT']}/bin/{windows_pins['PG_SERVER_EXE']}", b"postgres")
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
    assert f"{windows_pins['PG_ARCHIVE_ROOT']}/bin/{windows_pins['PG_SERVER_EXE']}" in names

    tar_path = tmp_path / "python.tar.gz"
    with tarfile.open(tar_path, "w:gz") as archive:
        source = tmp_path / "python.exe"
        source.write_bytes(b"python")
        archive.add(source, arcname=f"{windows_pins['PBS_ARCHIVE_ROOT']}/{windows_pins['PBS_PYTHON_EXE']}")
    with tarfile.open(tar_path, "r:gz") as archive:
        assert f"{windows_pins['PBS_ARCHIVE_ROOT']}/{windows_pins['PBS_PYTHON_EXE']}" in archive.getnames()

    # The fixture layout above is only a contract if the workflow extracts and
    # verifies exactly the pinned archive roots and executable filenames.
    stage_step = workflow_step_run(workflow_source, "Stage exact bundle layout")
    for pin in (
        "GARNET_SERVER_EXE",
        "PBS_ARCHIVE_ROOT",
        "PBS_PYTHON_EXE",
        "PG_ARCHIVE_ROOT",
        "PG_SERVER_EXE",
        "PG_CTL_EXE",
        "PG_DUMP_EXE",
        "PG_ISREADY_EXE",
        "PG_PSQL_EXE",
    ):
        assert f"steps.pins.outputs.{pin}" in stage_step, pin
    # FAR-2323: Garnet is not expanded from an archive; staging consumes the
    # self-contained publish directory the .NET build produced.
    assert "steps.garnet.outputs.garnet_dir" in stage_step
    assert "scripts/mxc_bundle_stage.py" in stage_step
    assert "mxc-artefact/windows-x64" in stage_step
    assert "VALKEY_ARCHIVE_ROOT" not in stage_step
    # FAR-2556 / FAR-2323: the runtime payload is handed to the staging function
    # as a whole PostgreSQL install prefix (bin + share + lib) plus the Garnet
    # publish directory. The workflow must not assemble that layout itself - one
    # producer, checked by the payload contract gate.
    assert "-PostgresSource $pgRoot" in stage_step
    assert "-GarnetSource $garnetDir" in stage_step
    assert "foreach ($subtree in @('bin','share','lib'))" in stage_step
    verify_step = workflow_step_run(workflow_source, "Verify staged binaries and launcher")
    assert "bin/GarnetServer.exe" in verify_step
    assert "bin/postgres.exe" in verify_step
    assert "redis/valkey-server.exe" not in verify_step
    assert "pg/bin/postgres.exe" not in verify_step


def test_garnet_is_built_from_pinned_source(repo_root: Path, windows_pins: dict[str, str], workflow_source: str) -> None:
    """FAR-2323: Garnet is published from a pinned commit, then RESP smoke-gated."""
    commit = windows_pins["GARNET_SOURCE_COMMIT"]
    assert re.fullmatch(r"[a-f0-9]{40}", commit)
    # FAR-2323 security pin: the Garnet main commit with patched .NET packages,
    # not the v2.2.15 tag commit (which carries the vulnerable package pins).
    assert commit == "3cb3b51c8743f9d900cf9afb2870a5eee088a40f"
    assert commit != "5d2fe0b28d59d6ba448aefa9a36fb1bb3879e8d9"
    # The MSYS2 Valkey build script is retired; no MSYS toolchain remains.
    assert not (repo_root / "scripts" / "windows" / "build-valkey.sh").exists()
    assert "msys2/setup-msys2@" not in workflow_source
    assert "msystem: MSYS" not in workflow_source
    assert "build-valkey.sh" not in workflow_source
    # The workflow sets up the .NET 10 SDK into an isolated install root so the
    # runner's newer preinstalled SDK cannot outrank the pinned 10.0.405 via
    # Garnet's global.json (rollForward: latestMajor).
    assert "actions/setup-dotnet@67a3573c9a986a3f9c594539f4ab511d57bb3ce9" in workflow_source
    assert "name: Set up .NET 10 SDK" in workflow_source
    assert "dotnet-version: '10.0.405'" in workflow_source
    setup_step = workflow_step(workflow_source, "Set up .NET 10 SDK")
    setup_env = setup_step.get("env")
    assert isinstance(setup_env, dict)
    assert setup_env["DOTNET_INSTALL_DIR"] == "${{ runner.temp }}\\dotnet-sdk"
    build_step = workflow_step(workflow_source, "Build Garnet from pinned source and prove PING on the build output")
    build_run = build_step["run"]
    assert isinstance(build_run, str)
    build_env = build_step.get("env", {})
    for pin in ("GARNET_SOURCE_REPO", "GARNET_SOURCE_COMMIT", "GARNET_VERSION", "GARNET_SERVER_EXE"):
        assert build_env[pin] == f"${{{{ steps.pins.outputs.{pin} }}}}", pin
    # Pinned source: fetch the tag by name only to see whether it resolves to
    # the pinned commit. FAR-2323 pins a Garnet main commit, so a tag that does
    # not resolve to the pin must fall back to fetching the pinned commit
    # directly instead of throwing on the mismatch. Check out the pinned
    # commit, assert HEAD matches, and assert the declared version.
    assert "refs/tags/" in build_run
    assert "rev-parse" in build_run
    assert "checkout --quiet --detach" in build_run
    assert "Version.props" in build_run
    assert "tagMatchesPin" in build_run
    assert "which is not the pinned commit" not in build_run
    assert "fetch --quiet --depth 1 origin $env:GARNET_SOURCE_COMMIT" in build_run
    # The NuGet audit stays on: the patched packages must pass restore on their
    # own (no NuGetAudit=false and no NU1903 warning suppression).
    assert "NuGetAudit" not in build_run
    assert "WarningsNotAsErrors" not in build_run
    assert "NU1903" not in build_run
    # Self-contained win-x64 publish of the GarnetServer project. The SDK probe
    # and the publish run from the Garnet source root so Garnet's global.json is
    # found, the resolved SDK must be the pinned 10.0.x, and the multi-targeted
    # project is published with an explicit target framework.
    assert "main/GarnetServer/GarnetServer.csproj" in build_run
    assert "dotnet publish" in build_run
    assert "-r win-x64" in build_run
    assert "--self-contained true" in build_run
    assert "Push-Location -LiteralPath $sourceDir" in build_run
    assert "Pop-Location" in build_run
    assert "if ($dotnetVersion -notmatch '^10\\.0\\.')" in build_run
    publish_command = "& dotnet publish $project -c Release -f net10.0 -r win-x64 --self-contained true -p:PublishSingleFile=false -o $publishDir"
    assert publish_command in build_run
    source_dir_push = build_run.index("Push-Location -LiteralPath $sourceDir")
    sdk_probe = build_run.index("$dotnetVersion = (& dotnet --version).Trim()")
    publish = build_run.index(publish_command)
    pop = build_run.index("Pop-Location")
    assert source_dir_push < sdk_probe < publish < pop
    # The build proves the produced server boots with password auth and Lua over
    # a raw RESP socket: AUTH, PING and SET/GET.
    for expected in (
        "Address = '127.0.0.1'",
        "AuthenticationMode = 'Password'",
        "EnableLua = $true",
        "garnet.conf",
        "AUTH",
        "PING",
        "SET",
        "GET",
        "socket.create_connection",
    ):
        assert expected in build_run, expected
    # The staged bundle is booted again from its final layout to prove the
    # self-contained runtime files beside bin/GarnetServer.exe load.
    ping_step = workflow_step_run(workflow_source, "Garnet source build PING smoke gate: bundled server starts and answers PING")
    assert "bin/GarnetServer.exe" in ping_step
    assert "--config-import-format" in ping_step
    assert "GarnetConf" in ping_step
    assert "PING" in ping_step.upper()
    assert "AUTH" in ping_step
    # Fail-closed provenance: the old community/Valkey pins are gone, and Garnet
    # stays source-built even though the downloaded external archives carry the
    # disclosure-only external-release-pinned label (FAR-3126).
    assert "SamuelMarks" not in workflow_source
    assert "garnet = @{ version='${{ steps.pins.outputs.GARNET_VERSION }}'; provenance='source-built'" in workflow_source
    assert "GARNET_PROVENANCE_POLICY -ne 'source-built'" in workflow_source
    assert "VALKEY_VERSION" not in workflow_source


def test_garnet_pin_falls_back_to_the_pinned_commit_when_the_tag_differs(windows_pins: dict[str, str], workflow_source: str) -> None:
    """FAR-2323: a main-commit pin outranks the release tag instead of failing."""
    build_run = workflow_step_run(workflow_source, "Build Garnet from pinned source and prove PING on the build output")
    tag_fetch = build_run.index("$tagSpec = 'refs/tags/{0}:refs/tags/{0}' -f $env:GARNET_VERSION")
    tag_flag = build_run.index("$tagMatchesPin = $false")
    tag_rev_parse = build_run.index("rev-parse ('refs/tags/'")
    mismatch_notice = build_run.index("resolves to $tagCommit, not the pinned commit $env:GARNET_SOURCE_COMMIT")
    fallback_fetch = build_run.index("fetch --quiet --depth 1 origin $env:GARNET_SOURCE_COMMIT")
    checkout = build_run.index("checkout --quiet --detach $env:GARNET_SOURCE_COMMIT")
    head_check = build_run.index("$checkedOut -ne $env:GARNET_SOURCE_COMMIT")
    version_check = build_run.index("<VersionPrefix>")
    assert tag_fetch < tag_flag < tag_rev_parse < mismatch_notice < fallback_fetch < checkout
    assert fallback_fetch < checkout < head_check < version_check
    # Only the fallback fetch failing aborts; a tag resolving elsewhere is a
    # notice, not a throw.
    assert 'throw "Could not fetch Garnet commit $env:GARNET_SOURCE_COMMIT"' in build_run
    assert "if (-not $tagMatchesPin) {" in build_run
    # FAR-3126: external-release-pinned is a disclosure label only, never a
    # provenance control; Inno Setup is pinned to an exact version and digest.
    assert windows_pins["EXTERNAL_ARCHIVE_PROVENANCE_POLICY"] == "disclosure-only"
    assert windows_pins["INNO_SETUP_VERSION"] == "6.7.3"
    assert windows_pins["INNO_SETUP_URL"] == "https://github.com/jrsoftware/issrc/releases/download/is-6_7_3/innosetup-6.7.3.exe"
    assert windows_pins["INNO_SETUP_SHA256"] == "9c73c3bae7ed48d44112a0f48e66742c00090bdb5bef71d9d3c056c66e97b732"
    assert windows_pins["GARNET_VERSION"] == "v2.2.15"


def _write_backend_root(backend_root: Path) -> None:
    """Write the backend root files staged beside ``backend/src`` (FAR-2346)."""
    (backend_root / "alembic.ini").write_text("[alembic]\nscript_location = src/farna/db/migrations\n", encoding="utf-8")
    (backend_root / "pyproject.toml").write_text('[project]\nname = "fixture"\n', encoding="utf-8")
    (backend_root / "uv.lock").write_text("version = 1\n", encoding="utf-8")


def _make_bundle_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, Path, Path]:
    """Create the minimal payload ``Invoke-WindowsBundleStaging`` accepts."""
    fixture = tmp_path / "fixture"
    python_root = fixture / "python"
    backend_root = fixture / "backend"
    backend_source = backend_root / "src"
    site_packages = fixture / "site-packages"
    frontend_dist = fixture / "frontend-dist"
    launcher = fixture / LAUNCHER_EXE_NAME
    for directory in (python_root, backend_source / "farna", site_packages, frontend_dist):
        directory.mkdir(parents=True)
    (python_root / "python.exe").write_bytes(b"python")
    (python_root / "python312.dll").write_bytes(b"dll")
    # FAR-3120: python3.dll is a required staging input (the abi3 _rust wheel
    # links it), so every fixture through Invoke-WindowsBundleStaging carries it.
    (python_root / "python3.dll").write_bytes(b"dll")
    (backend_source / "farna" / "__init__.py").write_text("", encoding="utf-8")
    (frontend_dist / "index.html").write_text("ok", encoding="utf-8")
    launcher.write_bytes(b"launcher")
    return python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, tmp_path / "stage"


@requires_powershell
def test_offline_staged_payload_contract(tmp_path: Path, repo_root: Path) -> None:
    """The staging function produces the payload layout the launcher expects."""
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    script = repo_root / "scripts" / "windows" / "build-launcher.ps1"
    python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, stage = _make_bundle_fixture(tmp_path)
    (site_packages / "modulo_dep").mkdir()
    (site_packages / "modulo_dep" / "__init__.py").write_text("", encoding="utf-8")
    _write_backend_root(backend_root)
    result = stage_bundle(script, stage, python_root, backend_source, site_packages, frontend_dist, launcher)
    assert result.returncode == 0, result.stderr
    expected_files = [
        stage / "runtime/python/python.exe",
        stage / "runtime/python/python312.dll",
        stage / "runtime/bin/python3.exe",
        stage / "runtime/bin/python312.dll",
        stage / "backend/src/farna/__init__.py",
        stage / "backend/alembic.ini",
        stage / "backend/pyproject.toml",
        stage / "backend/uv.lock",
        stage / "runtime/python/Lib/site-packages/modulo_dep/__init__.py",
        stage / "frontend-dist/index.html",
        stage / "bin" / LAUNCHER_EXE_NAME,
    ]
    for path in expected_files:
        assert path.is_file(), path
    # FAR-2346: the staged Alembic config is byte-identical to the source, so
    # the boot resolves backend/src/farna/db/migrations from the bundle.
    assert (stage / "backend/alembic.ini").read_bytes() == (backend_root / "alembic.ini").read_bytes()


@requires_powershell
def test_staging_fails_loudly_when_the_backend_has_no_alembic_ini(tmp_path: Path, repo_root: Path) -> None:
    """FAR-2346: a backend without alembic.ini must fail staging, not boot later."""
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    script = repo_root / "scripts" / "windows" / "build-launcher.ps1"
    python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, stage = _make_bundle_fixture(tmp_path)

    result = stage_bundle(script, stage, python_root, backend_source, site_packages, frontend_dist, launcher)
    assert not (backend_root / "alembic.ini").exists()
    assert result.returncode != 0
    assert "alembic.ini" in result.stderr
    assert not (stage / "backend/alembic.ini").exists()


@requires_powershell
def test_staging_copies_alembic_ini_even_when_pyproject_and_lock_are_absent(tmp_path: Path, repo_root: Path) -> None:
    """FAR-2346: only alembic.ini is required; pyproject.toml/uv.lock are optional."""
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    script = repo_root / "scripts" / "windows" / "build-launcher.ps1"
    python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, stage = _make_bundle_fixture(tmp_path)
    (backend_root / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")

    result = stage_bundle(script, stage, python_root, backend_source, site_packages, frontend_dist, launcher)
    assert result.returncode == 0, result.stderr
    assert (stage / "backend/alembic.ini").is_file()
    assert not (stage / "backend/pyproject.toml").exists()
    assert not (stage / "backend/uv.lock").exists()


def test_windows_bundle_staging_and_contract_require_backend_alembic_ini(repo_root: Path) -> None:
    """FAR-2346: the staging contract asserts backend/alembic.ini beside src."""
    installer_contract = (repo_root / "scripts" / "test-windows-installer.ps1").read_text(encoding="utf-8")
    assert "backend\\alembic.ini" in installer_contract
    assert "backend\\pyproject.toml" in installer_contract
    assert "backend\\uv.lock" in installer_contract
    assert "staging did not ship the backend root file" in installer_contract.lower()


def _stage_mxc_source(fixture: Path) -> Path:
    """A fake verified mxc-windows-x64 artefact source (FAR-3318)."""
    repo_root = Path(__file__).parents[4]
    pin = json.loads((repo_root / "deploy" / "mxc" / "PIN.json").read_text(encoding="utf-8"))
    platform = next(entry for entry in pin["platforms"] if entry["id"] == "windows-x64")
    assets = list(platform["assets"])
    mxc_source = fixture / "mxc-windows-x64"
    mxc_source.mkdir(parents=True)
    for name in assets:
        (mxc_source / name).write_text(f"mxc payload {name}", encoding="utf-8")
    (mxc_source / "LICENSE").write_text("\n".join(pin["licence_text_must_contain"]) + "\n", encoding="utf-8")
    provider_relative = "provider-def/00/provider_def.rs"
    (mxc_source / provider_relative).parent.mkdir(parents=True)
    (mxc_source / provider_relative).write_text("\n".join(pin["telemetry_posture"]["provider_def_must_contain"]) + "\n", encoding="utf-8")
    covered = [*assets, "LICENSE", provider_relative]
    sums_lines = [f"{sha256(mxc_source / name)}  {name}" for name in covered]
    (mxc_source / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
    licence_bytes = (mxc_source / "LICENSE").read_bytes()
    provider_bytes = (mxc_source / provider_relative).read_bytes()
    manifest = {
        "schema": 1,
        "platform": "windows-x64",
        "executor": platform["executor"],
        "containment": platform["containment"],
        "runner": platform["runner"],
        "target": platform["target"],
        "mxc": {
            "tag": pin["tag"],
            "commit": pin["commit"],
            "source_url": pin["source_url"],
            "licence": pin["licence"],
            "rust_channel": pin["rust_channel"],
        },
        "assets": [{"name": name, "size": (mxc_source / name).stat().st_size, "sha256": sha256(mxc_source / name)} for name in assets],
        "licence": {
            "spdx": pin["licence"],
            "file": "LICENSE",
            "source_path": pin["licence_file"],
            "size": len(licence_bytes),
            "sha256": hashlib.sha256(licence_bytes).hexdigest(),
        },
        "notices": [],
        "provider_defs": [
            {
                "file": provider_relative,
                "source_path": provider_relative,
                "size": len(provider_bytes),
                "sha256": hashlib.sha256(provider_bytes).hexdigest(),
            }
        ],
        "gates": {"findings": 0},
    }
    (mxc_source / "build-info.json").write_text(json.dumps(manifest), encoding="utf-8")
    return mxc_source


def _stage_payload_sources(fixture: Path) -> tuple[Path, Path]:
    """Build a PostgreSQL install prefix and a Garnet publish dir to stage from.

    The PostgreSQL source is shaped like the extracted official archive
    (``bin`` + ``share`` + ``lib``); the Garnet source is the self-contained
    publish output (GarnetServer.exe plus its runtime DLLs/assemblies) so a
    payload that only copied the entry point is caught.
    """
    postgres_root = fixture / "pgsql"
    postgres_bin = postgres_root / "bin"
    postgres_share = postgres_root / "share"
    postgres_lib = postgres_root / "lib"
    for directory in (postgres_bin, postgres_share / "timezone", postgres_share / "extension", postgres_lib):
        directory.mkdir(parents=True)
    for executable in ("initdb.exe", "postgres.exe", "pg_isready.exe", "pg_dump.exe"):
        (postgres_bin / executable).write_bytes(b"exe")
    (postgres_bin / "libiconv-2.dll").write_bytes(b"dll")
    (postgres_share / "postgres.bki").write_text("bki", encoding="utf-8")
    (postgres_share / "postgresql.conf.sample").write_text("conf", encoding="utf-8")
    (postgres_share / "extension" / "plpgsql.control").write_text("control", encoding="utf-8")
    (postgres_share / "timezone" / "UTC").write_text("tz", encoding="utf-8")
    (postgres_lib / "plpgsql.dll").write_bytes(b"dll")

    garnet_publish = fixture / "garnet-publish"
    garnet_publish.mkdir(parents=True)
    (garnet_publish / "GarnetServer.exe").write_bytes(b"server")
    (garnet_publish / "GarnetServer.dll").write_bytes(b"assembly")
    (garnet_publish / "coreclr.dll").write_bytes(b"runtime")
    return postgres_root, garnet_publish


def _run_payload_gate(repo_root: Path, bundle: Path) -> subprocess.CompletedProcess[str]:
    """Run the real contract gate against a produced tree, as the workflow does."""
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(repo_root / "backend" / "src")
    return subprocess.run(  # noqa: S603 - fixed gate script, isolated temp bundle
        [sys.executable, str(repo_root / "scripts" / "windows" / "check_windows_bundle_payload.py"), "--bundle", str(bundle)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
        env=environment,
    )


@requires_powershell
def test_staging_flattens_the_postgres_and_garnet_payload_into_the_resolver_layout(tmp_path: Path, repo_root: Path) -> None:
    """FAR-2556 / FAR-2323: the staged tree is the layout farna.launcher.entry resolves."""
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    script = repo_root / "scripts" / "windows" / "build-launcher.ps1"
    python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, stage = _make_bundle_fixture(tmp_path)
    _write_backend_root(backend_root)
    postgres_root, garnet_publish = _stage_payload_sources(tmp_path / "fixture")
    mxc_source = _stage_mxc_source(tmp_path / "fixture")

    result = stage_bundle(
        script,
        stage,
        python_root,
        backend_source,
        site_packages,
        frontend_dist,
        launcher,
        postgres_source=postgres_root,
        garnet_source=garnet_publish,
        mxc_source=mxc_source,
    )
    assert result.returncode == 0, result.stderr

    # PostgreSQL: the executables join the launcher's own bin directory and the
    # support trees sit beside it, which is what initdb needs.
    for relative in ("bin/initdb.exe", "bin/postgres.exe", "bin/pg_isready.exe", "bin/libiconv-2.dll", "share/postgres.bki", "share/postgresql.conf.sample", "share/extension/plpgsql.control", "share/timezone/UTC", "lib/plpgsql.dll"):
        assert (stage / relative).is_file(), relative
    # Garnet: the self-contained publish output lands in bin/ - GarnetServer.exe
    # plus its runtime assemblies - and no MSYS Valkey/Redis binaries exist.
    assert (stage / "bin/GarnetServer.exe").is_file()
    assert (stage / "bin/GarnetServer.dll").is_file()
    assert (stage / "bin/coreclr.dll").is_file()
    assert not (stage / "bin/redis-server.exe").exists()
    assert not (stage / "bin/redis-cli.exe").exists()
    assert not (stage / "bin/msys-2.0.dll").exists()
    # One layout only: the pre-FAR-2556 trees must not be produced as well.
    assert not (stage / "pg").exists()
    assert not (stage / "redis").exists()
    assert not (stage / "garnet").exists()
    assert (stage / "bin" / LAUNCHER_EXE_NAME).is_file()
    # FAR-3318: the verified pinned MXC tree lands at <bundle>/mxc with its
    # licence, checksum manifest and provenance record.
    for relative in ("mxc/wxc-exec.exe", "mxc/wxc-host-prep.exe", "mxc/winhttp-proxy-shim.exe", "mxc/plm.exe", "mxc/LICENSE", "mxc/SHA256SUMS", "mxc/build-info.json"):
        assert (stage / relative).is_file(), relative
    # FAR-2346: the backend root files travel beside backend/src.
    assert (stage / "backend/alembic.ini").is_file()
    assert (stage / "backend/pyproject.toml").is_file()
    assert (stage / "backend/uv.lock").is_file()

    # The produced tree passes the real build-time gate, which reads the
    # resolver's own requirement tuple.
    gate = _run_payload_gate(repo_root, stage)
    assert gate.returncode == 0, gate.stderr
    assert "PASS" in gate.stdout


def test_payload_gate_fails_the_pre_fix_layout(tmp_path: Path, repo_root: Path) -> None:
    """The layout that shipped (pg\\bin + redis\\valkey-*.exe) must fail the gate."""
    bundle = tmp_path / "bundle"
    for executable in ("initdb.exe", "postgres.exe", "pg_isready.exe"):
        (bundle / "pg" / "bin").mkdir(parents=True, exist_ok=True)
        (bundle / "pg" / "bin" / executable).write_bytes(b"exe")
    (bundle / "redis").mkdir(parents=True, exist_ok=True)
    (bundle / "redis" / "valkey-server.exe").write_bytes(b"server")
    (bundle / "redis" / "valkey-cli.exe").write_bytes(b"cli")
    (bundle / "bin").mkdir(parents=True, exist_ok=True)
    (bundle / "bin" / LAUNCHER_EXE_NAME).write_bytes(b"launcher")

    gate = _run_payload_gate(repo_root, bundle)
    assert gate.returncode == 1
    assert "bin/initdb.exe" in gate.stderr
    assert "bin/GarnetServer.exe" in gate.stderr
    assert "share/postgres.bki" in gate.stderr


@requires_powershell
def test_staged_bundle_writes_the_runtime_marker_the_installer_requires(tmp_path: Path, repo_root: Path) -> None:
    """modulo.iss refuses to compile without modulo-runtime.json at the bundle root."""
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    script = repo_root / "scripts" / "windows" / "build-launcher.ps1"
    python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, stage = _make_bundle_fixture(tmp_path)
    _write_backend_root(backend_root)
    result = stage_bundle(script, stage, python_root, backend_source, site_packages, frontend_dist, launcher, version="1.2.3")
    assert result.returncode == 0, result.stderr
    marker = json.loads((stage / "modulo-runtime.json").read_text(encoding="utf-8"))
    assert marker["contract"] == "native-windows-v1"
    assert marker["version"] == "1.2.3"
    assert (stage / "bin" / LAUNCHER_EXE_NAME).is_file()
    assert not (stage / LAUNCHER_EXE_NAME).exists()


@requires_powershell
def test_staging_twice_is_byte_identical_and_never_nests(tmp_path: Path, repo_root: Path) -> None:
    """Re-staging in preserve-existing mode must be idempotent for every payload."""
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    script = repo_root / "scripts" / "windows" / "build-launcher.ps1"
    python_root, backend_root, backend_source, site_packages, frontend_dist, launcher, stage = _make_bundle_fixture(tmp_path)
    # Name the backend source ``src`` so the historical push was
    # Copy-Item -Destination backend/src, which nested backend/src/src. Its
    # parent is the backend root that holds alembic.ini (FAR-2346).
    for directory in (
        python_root / "DLLs",
        python_root / "Lib" / "encodings",
        backend_source / "farna" / "core",
        site_packages / "modulo_dep",
        frontend_dist / "assets",
    ):
        directory.mkdir(parents=True)
    (python_root / "DLLs" / "vcruntime140.dll").write_bytes(b"runtime")
    (python_root / "Lib" / "encodings" / "utf_8.py").write_bytes(b"codec")
    (backend_source / "farna" / "core" / "engine.py").write_text("engine", encoding="utf-8")
    _write_backend_root(backend_root)
    (site_packages / "modulo_dep" / "__init__.py").write_text("", encoding="utf-8")
    (frontend_dist / "assets" / "app.js").write_text("app", encoding="utf-8")

    first = stage_bundle(script, stage, python_root, backend_source, site_packages, frontend_dist, launcher)
    assert first.returncode == 0, first.stderr
    initial = snapshot_tree(stage)
    assert initial
    assert (stage / "backend/src/farna/core/engine.py").is_file()
    assert (stage / "backend/alembic.ini").is_file()

    second = stage_bundle(
        script,
        stage,
        python_root,
        backend_source,
        site_packages,
        frontend_dist,
        launcher,
        preserve_existing=True,
    )
    assert second.returncode == 0, second.stderr
    assert snapshot_tree(stage) == initial
    assert not nested_duplicate_directories(stage)
    assert not (stage / "backend/src/src").exists()
    assert not (stage / "runtime/python/python").exists()
    assert not (stage / "runtime/python/Lib/site-packages/site-packages").exists()
    assert not (stage / "frontend-dist/frontend-dist").exists()


def test_launcher_clean_environment_contract(launcher_source: str) -> None:
    dangerous_names = (
        "PYTHONUSERBASE",
        "OPENSSL_CONF",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    )
    for name in dangerous_names:
        assert f'L"{name}"' not in launcher_source
    assert "build_clean_environment" in launcher_source
    assert "CREATE_UNICODE_ENVIRONMENT" in launcher_source
    assert "inherited_allowlist" in launcher_source
    # FAR-3537: the launcher forwards the explicit operator-safe FARNA_CONTROL_*
    # allowlist (never arbitrary inherited env; secrets stay out).
    assert "operator_env_allowlist" in launcher_source
    assert 'L"FARNA_CONTROL_SLOW_CALLBACK_WARN_MS"' in launcher_source


def test_launcher_contract(launcher_source: str) -> None:
    assert 'L"python3.exe"' in launcher_source
    assert "farna.cli.main" in launcher_source
    assert "CreateProcessW(python_exe" in launcher_source
    assert "CreateProcessW" in launcher_source
    assert 'L"python"' in launcher_source
    assert "return FALSE" in launcher_source


def test_launcher_path_is_bundle_bin_then_runtime_bin(launcher_source: str) -> None:
    """FAR-2346: PATH is <bundle>\\bin;<bundle>\\runtime\\bin with no redis or pg entries.

    FAR-2556 moved every bundled PostgreSQL/Redis executable into
    <bundle>\\bin, so the old composition
    (redis\\;<bundle>\\pg\\bin;<bundle>\\runtime\\bin) named directories that no
    longer exist and omitted the directory holding the bundled binaries. Pin
    the exact composition so reverting to the stale PATH fails this test.
    """
    assignments = [line.strip() for line in launcher_source.splitlines() if line.strip().startswith(("wcscpy(path_value,", "wcscat(path_value,"))]
    assert assignments == [
        "wcscpy(path_value, bundle_bin_dir);",
        'wcscat(path_value, L";");',
        "wcscat(path_value, runtime_bin);",
    ]
    assert "redis_dir" not in launcher_source
    assert "pg_bin" not in launcher_source


def test_launcher_command_line_size_includes_fixed_invocation(launcher_source: str) -> None:
    build_start = launcher_source.index("static wchar_t *build_command_line")
    build_end = launcher_source.index("static BOOL build_pythonpath", build_start)
    builder = launcher_source[build_start:build_end]

    assert 'static const wchar_t module_invocation[] = L" -m farna.cli.main";' in builder
    assert "checked_add_size(&total, wcslen(module_invocation))" in builder
    assert "if (total > SIZE_MAX / sizeof(wchar_t)) return NULL;" in builder
    assert "malloc(total * sizeof(wchar_t))" in builder
    assert "wcscpy(cursor, module_invocation)" in builder
    assert "size_t total = quoted_arg_length(python_exe) + 1" not in builder


def test_launcher_command_line_size_covers_zero_and_quoted_arguments(launcher_source: str) -> None:
    quoted_start = launcher_source.index("static BOOL quoted_arg_length")
    quoted_end = launcher_source.index("static wchar_t *append_quoted_arg", quoted_start)
    quoted_length = launcher_source[quoted_start:quoted_end]
    build_start = launcher_source.index("static wchar_t *build_command_line")
    build_end = launcher_source.index("static BOOL build_pythonpath", build_start)
    builder = launcher_source[build_start:build_end]

    assert "size_t result = 2;" in quoted_length
    assert "if (*cursor == L'\"' && !checked_add_size" in quoted_length
    assert "backslashes > (SIZE_MAX - result) / 2" in quoted_length
    assert "for (index = 1; index < argc; index++)" in builder
    assert "checked_add_size(&total, argument_length)" in builder
    assert "checked_add_size(&total, 1)" in builder
    assert "while (backslashes > 0)" in launcher_source


def test_workflow_contract(workflow_source: str, build_script_source: str) -> None:
    assert "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333" in workflow_source
    assert "actions/attest-build-provenance@4d101475d8b20a2381f78447822ac1eab6504dd8" in workflow_source
    assert "Invoke-Expression" not in workflow_source
    assert "runtime/python" in workflow_source
    assert workflow_source.count("Invoke-WindowsBundleStaging") == 1
    assert "python312.dll" in build_script_source
    assert "backend/src" in workflow_source
    assert "runtime/python/Lib/site-packages" in workflow_source
    assert "frontend-dist" in workflow_source
    assert "runtime/bin/python3.exe" in workflow_source
    # FAR-2556 / FAR-2323: one staging producer (-PostgresSource / -GarnetSource)
    # plus the build-time gate that checks the produced tree against the resolver.
    assert "-PostgresSource $pgRoot" in workflow_source
    assert "-GarnetSource $garnetDir" in workflow_source
    assert "-MxcSource $mxcStaged" in workflow_source
    assert "scripts/mxc_bundle_stage.py" in workflow_source
    assert "mxc-windows-x64" in workflow_source
    assert "scripts/mxc_bundle_smoke.py" in workflow_source
    assert "check_windows_bundle_payload.py" in workflow_source
    # FAR-2323: the pinned source build and its RESP smoke gates.
    assert "actions/setup-dotnet@" in workflow_source
    assert "Garnet source build PING smoke gate" in workflow_source
    gate_step = workflow_step_run(workflow_source, "Bundle payload contract gate (resolver vs staged tree)")
    assert "--bundle $stage" in gate_step
    assert "runtime/bin/python3.exe" in gate_step
    assert "Get-Date -AsUTC" in workflow_source
    assert "subject-path: windows-artifacts/windows-native-artifacts.zip" in workflow_source
    assert "--help" in workflow_source


def test_staged_launcher_help_check_flattens_multiline_output(workflow_source: str) -> None:
    """The launcher --help gate flattens PowerShell's line array before matching (FAR-2346).

    ``-notmatch`` over an array filters per line and is truthy whenever any line
    lacks the product name, so the multi-line help output must be joined first.
    """
    step = workflow_step_run(workflow_source, STAGED_RUNTIME_STEP_NAME)
    assert "$helpText = $help -join" in step
    assert "($helpText -notmatch 'farna-control')" in step
    assert "$help -notmatch" not in step


def test_build_launcher_help_check_flattens_multiline_output(build_script_source: str) -> None:
    """build-launcher.ps1's staged --help gate flattens output before matching (FAR-2346).

    ``Test-WindowsStagedRuntime`` runs ``--help`` and the same array-``-notmatch``
    bug applies: without flattening, any multi-line help output makes the gate
    throw even when every line is fine. Mirror the workflow assertion.
    """
    start = build_script_source.index("function Test-WindowsStagedRuntime")
    end = build_script_source.index("function Save-ProcessEnvVar", start)
    function = build_script_source[start:end]
    assert '$helpText = $help -join "`n"' in function
    assert "($helpText -notmatch 'Usage')" in function
    assert "$help -notmatch" not in function


def test_launcher_contract_helper_joins_output_before_matching(repo_root: Path) -> None:
    """FAR-2346: create-windows-launcher.ps1 joins --help output before -notmatch."""
    helper = (repo_root / "scripts" / "create-windows-launcher.ps1").read_text(encoding="utf-8")
    assert '$helpText = $helpResult -join "`n"' in helper
    assert 'if ($helpText -notmatch "\\b$cmd\\b")' in helper
    assert "if ($helpResult -notmatch" not in helper
    assert '$doctorHelpText = $doctorHelp -join "`n"' in helper
    assert "if ($doctorHelpText -notmatch '--report')" in helper
    assert "if ($doctorHelp -notmatch '--report')" not in helper


def test_manifest_round_trip(tmp_path: Path, workflow_source: str) -> None:
    manifest_step = workflow_step_run(workflow_source, "Create manifest and payload archive")
    # Every manifest field must be sourced from a pin, a verified download or the
    # produced binary, never from a literal, or the provenance record could drift
    # from the payload. FAR-2323: Garnet's provenance is its pinned source commit
    # and the hashes of OUR published binaries, not a downloaded archive digest.
    sources = (
        "steps.pins.outputs.GARNET_VERSION",
        "steps.pins.outputs.GARNET_SOURCE_REPO",
        "steps.pins.outputs.GARNET_SOURCE_COMMIT",
        "steps.garnet.outputs.server_sha256",
        "steps.garnet.outputs.publish_sha256",
        "steps.garnet.outputs.dotnet_version",
        "steps.pins.outputs.PBS_CPYTHON_VERSION",
        "steps.pins.outputs.PBS_RELEASE",
        "steps.downloads.outputs.python_sha256",
        "steps.pins.outputs.PG_VERSION",
        "steps.downloads.outputs.postgres_sha256",
    )
    for source in sources:
        assert "${{ " + source + " }}" in manifest_step, source
    for section in ("garnet", "python", "postgres", "mxc", "toolchain", "generated_at", "generated_by"):
        assert f"{section} =" in manifest_step, section
    assert "mxc/build-info.json" in manifest_step
    assert "mxc = @{ platform=$mxcInfo.platform" in manifest_step
    assert "provenance='source-built'" in manifest_step
    assert "runtime_identifier='win-x64'" in manifest_step
    assert "self_contained=$true" in manifest_step
    # FAR-3126: downloaded external archives (PostgreSQL, CPython) are marked
    # external-release-pinned with the explicit disclosure-only policy label;
    # this is never a provenance control.
    assert manifest_step.count("provenance='external-release-pinned'") == 2
    assert manifest_step.count("provenance_policy='${{ steps.pins.outputs.EXTERNAL_ARCHIVE_PROVENANCE_POLICY }}'") == 2
    assert "EXTERNAL_ARCHIVE_PROVENANCE_POLICY -ne 'disclosure-only'" in workflow_source
    assert "provenance='source-built'; provenance_policy='${{ steps.pins.outputs.GARNET_PROVENANCE_POLICY }}'" in manifest_step
    assert 'generated_by = "github-actions-${{ github.run_id }}"' in manifest_step
    assert "ConvertTo-Json -Depth 5" in manifest_step
    # FAR-3126: the manifest records the pinned/verified toolchain (runner image,
    # MSVC, Python, Node, uv, pnpm, .NET SDK).
    for toolchain_source in (
        "steps.garnet.outputs.dotnet_version",
        "steps.launcher.outputs.msvc_toolset",
        "steps.launcher.outputs.msvc_compiler_version",
        "steps.launcher.outputs.visual_studio_version",
        "steps.toolchain.outputs.python_version",
        "steps.toolchain.outputs.node_version",
        "steps.toolchain.outputs.uv_version",
        "steps.toolchain.outputs.pnpm_version",
        "$env:ImageOS",
        "$env:ImageVersion",
    ):
        assert toolchain_source in manifest_step, toolchain_source
    assert "runner_label = 'windows-2025'" in manifest_step

    # The emitted manifest shape survives the JSON round trip the workflow relies on.
    payload = {
        "garnet": {
            "version": "v2.2.15",
            "provenance": "source-built",
            "source_repo": "https://github.com/microsoft/garnet.git",
            "source_commit": "3cb3b51c8743f9d900cf9afb2870a5eee088a40f",
            "runtime_identifier": "win-x64",
            "self_contained": True,
            "server_sha256": "a" * 64,
            "publish_sha256": "b" * 64,
            "dotnet_sdk": "10.0.405",
        },
        "python": {"version": "3.12.14", "release": "20260901", "archive_sha256": "c" * 64},
        "postgres": {"version": "16.15", "archive_sha256": "d" * 64},
        "mxc": {
            "platform": "windows-x64",
            "executor": "wxc-exec.exe",
            "containment": "processcontainer",
            "tag": "v1.0.0",
            "commit": "7bf210247986cb73b1b314df60c2f1109c479c0b",
            "licence": "MIT",
            "assets": [{"name": "wxc-exec.exe", "size": 5, "sha256": "e" * 64}],
            "gates": {"findings": 0},
        },
        "generated_at": "2026-12-14T00:00:00Z",
        "generated_by": "github-actions-1",
    }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    assert json.loads(manifest.read_text(encoding="utf-8")) == payload


# ---------------------------------------------------------------------------
# FAR-3047: the Windows bundle ships the optional Docker client and the
# release's pinned Bundled Runner image reference.
#
# FAR-3045 closed this for the macOS app and the Linux bundle; the Windows
# payload still synced the backend without the `docker` extra and staged
# backend/src without injecting the resolved BUNDLED_RUNNER_IMAGE_REF. A Windows
# install with Docker Desktop running therefore reported
# runner_workspace_reconcile degraded ("No module named 'aiodocker'"), and the
# committed all-zero placeholder would ship as the runner image pin.
# ---------------------------------------------------------------------------


def test_backend_sync_installs_the_docker_extra(workflow_source: str, repo_root: Path) -> None:
    """The bundle's backend sync must install the optional Docker client.

    The extra is what makes ``aiodocker`` importable in the bundled runtime, so a
    sync that omits it produces a bundle whose Docker engine is unusable.
    """
    sync_step = workflow_step_run(workflow_source, DOCKER_SYNC_STEP_NAME)
    assert "uv sync --project backend --frozen --no-dev --no-install-project --extra docker" in sync_step
    # The dependency contract is asserted on the produced environment, not only
    # requested from uv: a sync that silently resolved nothing still fails here.
    assert "backend/.venv/Lib/site-packages/aiodocker" in sync_step

    # The extra must exist, and must be the one that provides aiodocker.
    project = tomllib.loads((repo_root / "backend" / "pyproject.toml").read_text(encoding="utf-8"))
    docker_extra = project["project"]["optional-dependencies"]["docker"]
    assert any(requirement.startswith("aiodocker") for requirement in docker_extra)


def test_workflow_declares_the_runner_image_pin_inputs(workflow_source: str) -> None:
    """A release caller must be able to hand the bundle a pinned runner image."""
    workflow = yaml.safe_load(workflow_source)
    triggers = workflow.get("on", workflow.get(True))
    inputs = triggers["workflow_call"]["inputs"]
    assert inputs["runner_image_ref"]["type"] == "string"
    assert not inputs["runner_image_ref"]["default"]
    assert inputs["require_runner_image_pin"]["type"] == "boolean"
    # Fail closed by default, exactly like the macOS/Linux bundle call sites: a
    # release build that forgets the reference must not silently ship the
    # placeholder.
    assert inputs["require_runner_image_pin"]["default"] is True


def test_runner_image_pin_step_injects_into_the_staged_template(workflow_source: str) -> None:
    """The pin is injected into the STAGED copy, then verified fail-closed."""
    step = workflow_step(workflow_source, RUNNER_IMAGE_PIN_STEP_NAME)
    environment = step.get("env")
    assert isinstance(environment, dict)
    assert environment["RUNNER_IMAGE_REF"] == "${{ inputs.runner_image_ref }}"
    assert environment["REQUIRE_RUNNER_IMAGE_PIN"] == "${{ inputs.require_runner_image_pin }}"

    run_body = workflow_step_run(workflow_source, RUNNER_IMAGE_PIN_STEP_NAME)
    # One implementation for every native bundle: the shared helper, never a
    # second literal rewrite of the constant.
    assert "scripts/inject_bundled_runner_image_ref.py" in run_body
    assert "backend/src/farna/db/bundled_runner_template.py" in run_body
    assert "$stage" in run_body
    assert "--image-ref" in run_body
    assert "--check" in run_body
    # A required pin with no reference is a hard failure, never a skipped gate.
    assert "received no runner_image_ref" in run_body
    # A validation build (push/PR/schedule/dispatch) publishes nothing, so it
    # states that the gate did not apply instead of passing silently.
    assert "the pin gate is off for this validation build" in run_body


def test_pin_and_runtime_gates_run_before_the_payload_is_packaged(workflow_source: str) -> None:
    """A gate that runs after the archive is written cannot block it."""
    names = [str(step.get("name")) for step in artifact_workflow_steps(workflow_source)]
    packaged = names.index(PACKAGE_STEP_NAME)
    assert names.index(RUNNER_IMAGE_PIN_STEP_NAME) < packaged
    assert names.index(STAGED_RUNTIME_STEP_NAME) < packaged

    # The Docker-client gate lives in the staged-runtime proof, which this step
    # runs against the real bundle.
    staged_runtime_run = workflow_step_run(workflow_source, STAGED_RUNTIME_STEP_NAME)
    assert "./scripts/test-windows-installer.ps1 -StagedBundle $stage" in staged_runtime_run


def test_staged_runtime_proof_imports_the_docker_client(build_script_source: str) -> None:
    """The staged-runtime proof must fail when aiodocker is absent.

    The install is only as good as the assertion: without an import from the
    bundle's own interpreter, a sync that dropped the extra passes every
    file-existence check and fails on the operator's host.
    """
    start = build_script_source.index("function Test-WindowsStagedRuntime")
    end = build_script_source.index("function Save-ProcessEnvVar", start)
    proof = build_script_source[start:end]
    assert "import aiodocker" in proof
    assert "$aiodockerExit -ne 0" in proof
    # The failure names the cause and the fix, so the red build is actionable.
    assert "'docker' extra" in proof
    assert "uv sync --extra docker" in proof


def _run_pin_helper(repo_root: Path, template: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the shared injection helper exactly as the bundle build does."""
    command = [sys.executable, str(repo_root / "scripts" / "inject_bundled_runner_image_ref.py"), "--template", str(template), *arguments]
    return subprocess.run(  # noqa: S603 - fixed helper script, isolated temp template copy
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_runner_image_pin_gate_fails_the_placeholder_and_passes_once_injected(tmp_path: Path, repo_root: Path) -> None:
    """Fail-then-pass proof of the gate the workflow step applies.

    The committed template carries the all-zero placeholder, so the un-injected
    staged copy must fail the check; injecting the release's pinned digest must
    make it pass. This is the exact sequence the workflow step runs.
    """
    template = tmp_path / "bundled_runner_template.py"
    template.write_text((repo_root / "backend" / "src" / "farna" / "db" / "bundled_runner_template.py").read_text(encoding="utf-8"), encoding="utf-8")

    before = _run_pin_helper(repo_root, template, "--check")
    assert before.returncode == 1
    assert "all-zero placeholder" in before.stderr

    pinned_ref = f"{RUNNER_OPENCODE_REPOSITORY}@sha256:{'a' * 64}"
    injected = _run_pin_helper(repo_root, template, "--image-ref", pinned_ref)
    assert injected.returncode == 0, injected.stderr

    after = _run_pin_helper(repo_root, template, "--check")
    assert after.returncode == 0, after.stderr
    assert pinned_ref in after.stderr

    # The helper refuses to inject the placeholder itself: the gate cannot be
    # satisfied by writing the value it exists to reject.
    placeholder_ref = f"{RUNNER_OPENCODE_REPOSITORY}@sha256:{'0' * 64}"
    refused = _run_pin_helper(repo_root, template, "--image-ref", placeholder_ref)
    assert refused.returncode == 1
    assert "all-zero placeholder" in refused.stderr


# ---------------------------------------------------------------------------
# FAR-3126: payload digest + attestation, installer attestation in the signing
# job, pinned toolchain, SBOM/signed-manifest native digests and disclosure label.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def installer_workflow_source(repo_root: Path) -> str:
    return (repo_root / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def release_workflow_source(repo_root: Path) -> str:
    return (repo_root / ".github" / "workflows" / "release-unified.yml").read_text(encoding="utf-8")


def test_windows_artifacts_exports_payload_sha256_through_workflow_call(workflow_source: str) -> None:
    """FAR-3126: the payload digest crosses the reusable-workflow boundary."""
    workflow = yaml.safe_load(workflow_source)
    triggers = workflow.get("on", workflow.get(True))
    outputs = triggers["workflow_call"]["outputs"]
    assert outputs["payload_sha256"]["value"] == "${{ jobs.download-and-verify.outputs.payload_sha256 }}"
    job = workflow["jobs"]["download-and-verify"]
    assert job["outputs"]["payload_sha256"] == "${{ steps.package.outputs.payload_sha256 }}"
    assert "payload_sha256=$payloadHash" in workflow_step_run(workflow_source, PACKAGE_STEP_NAME)


def test_manifest_records_the_toolchain_and_runner_image(workflow_source: str) -> None:
    """FAR-3126: the toolchain is pinned and recorded in the attested payload manifest."""
    assert "runs-on: windows-2025" in workflow_source
    assert "runs-on: windows-latest" not in workflow_source
    toolchain_step = workflow_step_run(workflow_source, "Record toolchain versions")
    for command in ("'python'", "'node'", "'uv'", "'pnpm'"):
        assert f"Get-ToolVersion {command}" in toolchain_step, command
    manifest_step = workflow_step_run(workflow_source, PACKAGE_STEP_NAME)
    assert "$toolchain = [ordered]@{" in manifest_step
    assert "toolchain = $toolchain" in manifest_step
    assert "if (-not $imageOs -or -not $imageVersion)" in manifest_step
    assert "msvc_toolset" in manifest_step
    assert "python = '${{ steps.toolchain.outputs.python_version }}'" in manifest_step
    assert "node = '${{ steps.toolchain.outputs.node_version }}'" in manifest_step
    assert "uv = '${{ steps.toolchain.outputs.uv_version }}'" in manifest_step
    assert "dotnet_sdk = '${{ steps.garnet.outputs.dotnet_version }}'" in manifest_step


def setup_uv_versions(workflow_source: str) -> list[str]:
    """Return the ``with.version`` value of every astral-sh/setup-uv step."""
    workflow = yaml.safe_load(workflow_source)
    versions: list[str] = []
    for job in workflow["jobs"].values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps", []):
            if not isinstance(step, dict):
                continue
            if not str(step.get("uses", "")).startswith("astral-sh/setup-uv@"):
                continue
            with_block = step.get("with", {})
            version = with_block.get("version")
            assert isinstance(version, str), "astral-sh/setup-uv step must pin with.version"
            versions.append(version)
    return versions


def test_workflow_pins_python_toolchain_inputs(workflow_source: str, repo_root: Path) -> None:
    """FAR-3126: uv and the build-script Python are pinned, not floating."""
    uv_versions = setup_uv_versions(workflow_source)
    assert uv_versions
    for version in uv_versions:
        # Exact X.Y.Z only: no leading v, caret or range spec.
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    smoke_source = (repo_root / ".github" / "workflows" / "windows-import-smoke.yml").read_text(encoding="utf-8")
    smoke_versions = setup_uv_versions(smoke_source)
    assert smoke_versions
    for version in smoke_versions:
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    # The two workflows share the uv pin and must move together.
    assert set(uv_versions) == set(smoke_versions)
    assert "python-version: '3.12.4'" in workflow_source
    launcher_step = workflow_step(workflow_source, "Build native launcher")
    assert isinstance(launcher_step.get("id"), str)
    assert launcher_step["id"] == "launcher"
    launcher_run = workflow_step_run(workflow_source, "Build native launcher")
    assert "msvc_toolset=" in launcher_run
    assert "msvc_compiler_version=" in launcher_run
    assert "visual_studio_version=" in launcher_run
    assert "VC/Tools/MSVC" in launcher_run


def test_installer_verifies_payload_digest_and_attestation_before_staging(installer_workflow_source: str, repo_root: Path) -> None:
    """FAR-3126: fail closed on missing/mismatched digest or unverifiable attestation."""
    workflow = yaml.safe_load(installer_workflow_source)
    inputs = workflow.get("on", workflow.get(True))["workflow_call"]["inputs"]
    assert inputs["payload_sha256"]["type"] == "string"
    assert inputs["payload_sha256"]["required"] is False
    node = next(step for step in workflow["jobs"]["build"]["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
    assert node["with"]["name"] == "windows-native-artifacts"

    steps = workflow["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    verify_name = "Verify payload digest and attestation"
    assert names.index("Download native Windows payload") < names.index(verify_name) < names.index("Stage native Windows payload")
    verify = next(step for step in steps if step.get("name") == verify_name)
    assert verify["if"] == "${{ inputs.mode != 'dry-run' }}"
    assert verify["env"]["PAYLOAD_SHA256"] == "${{ inputs.payload_sha256 }}"
    assert verify["env"]["GH_TOKEN"] == "${{ github.token }}"
    verify_run = verify["run"]
    assert ". ./scripts/windows/windows-payload-verify.ps1" in verify_run
    assert "Assert-WindowsPayloadVerified -ArchivePath $archive" in verify_run
    assert "VERIFIED_PAYLOAD_SHA256=$actual" in verify_run
    helper_source = (repo_root / "scripts" / "windows" / "windows-payload-verify.ps1").read_text(encoding="utf-8")
    assert "Get-FileHash -Algorithm SHA256" in helper_source
    assert "gh attestation verify $ArchivePath --repo $Repository" in helper_source
    assert helper_source.index("$actual -ne $expected") < helper_source.index("gh attestation verify")
    # The build job needs attestations: read to verify the payload attestation.
    assert workflow["jobs"]["build"]["permissions"]["attestations"] == "read"


def test_release_unified_passes_the_payload_digest_to_the_installer(release_workflow_source: str) -> None:
    """FAR-3126: the release caller threads the payload digest into windows-installer."""
    workflow = yaml.safe_load(release_workflow_source)
    with_inputs = workflow["jobs"]["windows-installer"]["with"]
    assert with_inputs["payload_sha256"] == "${{ needs.windows-native-artifacts.outputs.payload_sha256 }}"
    assert "windows-native-artifacts" in workflow["jobs"]["windows-installer"]["needs"]


def test_installer_signing_job_verifies_the_embedded_farna_labs_signer(installer_workflow_source: str, repo_root: Path) -> None:
    """FAR-3125: installer signing must not trust the Windows catalog signer."""
    workflow = yaml.safe_load(installer_workflow_source)
    steps = workflow["jobs"]["sign"]["steps"]
    names = [step.get("name") for step in steps]
    verify_name = "Verify embedded signer certificate (envelope + nested)"
    assert verify_name in names
    assert names.index("Sign with Azure Trusted Signing") < names.index(verify_name)
    assert names.index(verify_name) < names.index("Verify signed installer and record its digest")
    verify = next(step for step in steps if step.get("name") == verify_name)
    run = verify["run"]
    for marker in (
        "Get-PeSignedDataBlobs",
        "Get-SignerSubjects",
        "CheckSignature",
        "1.3.6.1.4.1.311.2.4.1",
        "SignedCms",
        "No signer certificate contains the company identity",
    ):
        assert marker in run, marker
    assert "$subject -notlike" not in run

    canary = yaml.safe_load((repo_root / ".github" / "workflows" / "signing-canary.yml").read_text(encoding="utf-8"))
    canary_steps = next(iter(canary["jobs"].values()))["steps"]
    canary_verify = next(step for step in canary_steps if str(step.get("name", "")).startswith("Verify Authenticode signature"))
    canary_run = canary_verify["run"]
    start = canary_run.index("function Get-PeSignedDataBlobs")
    end = canary_run.index("$blobs = Get-PeSignedDataBlobs", start)
    verify_start = run.index("function Get-PeSignedDataBlobs")
    verify_end = run.index("$blobs = Get-PeSignedDataBlobs", verify_start)
    assert run[verify_start:verify_end] == canary_run[start:end]


_SIGNING_PE_FIXTURE_SCRIPT = r"""
param([string]$OutPath, [string]$Subject, [switch]$Tamper, [string]$NestedSubject)
$ErrorActionPreference = 'Stop'
function New-TestCertificate([string]$CertSubject) {
  $certRsa = [System.Security.Cryptography.RSA]::Create(2048)
  $certReq = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(
    $CertSubject, $certRsa,
    [System.Security.Cryptography.HashAlgorithmName]::SHA256,
    [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
  return $certReq.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1), [DateTimeOffset]::UtcNow.AddDays(30))
}
$cert = New-TestCertificate $Subject
$content = [System.Text.Encoding]::ASCII.GetBytes('payload')
$cmsSigner = [System.Security.Cryptography.Pkcs.CmsSigner]::new($cert)
if ($NestedSubject) {
  $nestedCert = New-TestCertificate $NestedSubject
  $nestedCms = [System.Security.Cryptography.Pkcs.SignedCms]::new([System.Security.Cryptography.Pkcs.ContentInfo]::new($content), $false)
  $nestedCms.ComputeSignature([System.Security.Cryptography.Pkcs.CmsSigner]::new($nestedCert))
  $nestedOid = [System.Security.Cryptography.Oid]::new('1.3.6.1.4.1.311.2.4.1')
  $nestedAsn = [System.Security.Cryptography.AsnEncodedData]::new($nestedOid, $nestedCms.Encode())
  $nestedValues = [System.Security.Cryptography.AsnEncodedDataCollection]::new($nestedAsn)
  $nestedAttr = [System.Security.Cryptography.CryptographicAttributeObject]::new($nestedOid, $nestedValues)
  $null = $cmsSigner.UnsignedAttributes.Add($nestedAttr)
}
$cms = [System.Security.Cryptography.Pkcs.SignedCms]::new([System.Security.Cryptography.Pkcs.ContentInfo]::new($content), $false)
$cms.ComputeSignature($cmsSigner)
$der = $cms.Encode()
if ($Tamper) { $der[$der.Length - 5] = $der[$der.Length - 5] -bxor 0xFF }
$pe = New-Object byte[] 0x200
$pe[0] = 0x4D; $pe[1] = 0x5A
[BitConverter]::GetBytes([int]0x80).CopyTo($pe, 0x3C)
$pe[0x80] = 0x50; $pe[0x81] = 0x45
[BitConverter]::GetBytes([uint16]0x20B).CopyTo($pe, 0x98)
$certOffset = $pe.Length
$entryLen = 8 + $der.Length
$padded = ($entryLen + 7) -band -bnot 7
$out = New-Object byte[] ($pe.Length + $padded)
[Array]::Copy($pe, $out, $pe.Length)
[BitConverter]::GetBytes([uint32]$entryLen).CopyTo($out, $certOffset)
[BitConverter]::GetBytes([uint16]0x0200).CopyTo($out, $certOffset + 4)
[BitConverter]::GetBytes([uint16]0x0002).CopyTo($out, $certOffset + 6)
[Array]::Copy($der, 0, $out, $certOffset + 8, $der.Length)
[BitConverter]::GetBytes([uint32]$certOffset).CopyTo($out, 0x128)
[BitConverter]::GetBytes([uint32]$padded).CopyTo($out, 0x12C)
[IO.File]::WriteAllBytes($OutPath, $out)
"""

_INSTALLER_VERIFIER_HARNESS_PREFIX = r"""
function Get-AuthenticodeSignature {
  param([string]$FilePath)
  return [pscustomobject]@{
    Status = 'Valid'
    SignatureType = 'Embedded'
    SignerCertificate = [pscustomobject]@{
      Subject = 'CN=Microsoft Windows, O=Microsoft Corporation, L=Redmond, S=Washington, C=US'
      Thumbprint = '31337'
    }
  }
}
"""


def _run_installer_signer_verifier(
    tmp_path: Path,
    repo_root: Path,
    *,
    subject: str,
    tamper: bool,
    nested_subject: str | None = None,
) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None
    workflow = yaml.safe_load((repo_root / ".github" / "workflows" / "windows-installer.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["sign"]["steps"]
    step = next(candidate for candidate in steps if candidate.get("name") == "Verify embedded signer certificate (envelope + nested)")
    verifier = tmp_path / "verify-embedded-signer.ps1"
    verifier.write_text(_INSTALLER_VERIFIER_HARNESS_PREFIX + str(step["run"]), encoding="utf-8")
    fixture_script = tmp_path / "make-signed-pe.ps1"
    fixture_script.write_text(_SIGNING_PE_FIXTURE_SCRIPT, encoding="utf-8")

    runner_temp = tmp_path / "runner-temp"
    installer_dir = runner_temp / "native-installer"
    installer_dir.mkdir(parents=True)
    version = "1.2.3"
    exe = installer_dir / f"farna-control-{version}-windows-amd64.exe"

    def _powershell(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        command = [POWERSHELL, "-NoProfile", "-NonInteractive"]
        if sys.platform == "win32":
            command += ["-ExecutionPolicy", "Bypass"]
        return subprocess.run(  # noqa: S603 - resolved PowerShell and test-owned fixture paths
            command + args,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env=env,
        )

    base_env = dict(os.environ)
    fixture_args = ["-File", str(fixture_script), "-OutPath", str(exe), "-Subject", subject]
    if tamper:
        fixture_args.append("-Tamper")
    if nested_subject is not None:
        fixture_args += ["-NestedSubject", nested_subject]
    build = _powershell(fixture_args, base_env)
    assert build.returncode == 0, build.stderr

    verify_env = dict(base_env)
    verify_env["RUNNER_TEMP"] = str(runner_temp)
    verify_env["VERSION_NUM"] = version
    return _powershell(["-File", str(verifier)], verify_env)


@requires_powershell
def test_installer_verifier_passes_for_the_farna_labs_embedded_signer(tmp_path: Path, repo_root: Path) -> None:
    """Executing the shipped verification accepts an embedded FARNA LABS signer."""
    result = _run_installer_signer_verifier(
        tmp_path,
        repo_root,
        subject="CN=FARNA LABS LTD, O=FARNA LABS LTD, L=London, C=GB",
        tamper=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Company identity verified in:" in result.stdout + result.stderr


@requires_powershell
def test_installer_verifier_rejects_the_microsoft_windows_signer(tmp_path: Path, repo_root: Path) -> None:
    """An outer-only Microsoft-signed envelope must not satisfy the company-identity check."""
    result = _run_installer_signer_verifier(
        tmp_path,
        repo_root,
        subject="CN=Microsoft Windows, O=Microsoft Corporation, L=Redmond, S=Washington, C=US",
        tamper=False,
    )
    assert result.returncode == 1, result.stderr
    assert "No signer certificate contains the company identity" in result.stdout + result.stderr


@requires_powershell
def test_installer_verifier_accepts_farna_labs_signer_nested_inside_microsoft_envelope(tmp_path: Path, repo_root: Path) -> None:
    """FAR-3125: Azure dual-signs; the FARNA LABS cert is a nested SPC_NESTED_SIGNATURE."""
    result = _run_installer_signer_verifier(
        tmp_path,
        repo_root,
        subject="CN=Microsoft Windows, O=Microsoft Corporation, L=Redmond, S=Washington, C=US",
        nested_subject="CN=FARNA LABS LTD, O=FARNA LABS LTD, L=London, C=GB",
        tamper=False,
    )
    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "signature[0]/nested: signature verified" in combined
    assert "Company identity verified in:" in combined
    assert "FARNA LABS LTD" in combined


@requires_powershell
def test_installer_verifier_rejects_a_tampered_embedded_signature(tmp_path: Path, repo_root: Path) -> None:
    """A FARNA LABS cert with a corrupted signature must fail cryptographic verification."""
    result = _run_installer_signer_verifier(
        tmp_path,
        repo_root,
        subject="CN=FARNA LABS LTD, O=FARNA LABS LTD, L=London, C=GB",
        tamper=True,
    )
    assert result.returncode == 1, result.stderr
    assert "signature failed to verify" in result.stdout + result.stderr


def test_installer_attestation_is_minted_in_the_signing_job(installer_workflow_source: str, repo_root: Path) -> None:
    """FAR-3126: no separate download-and-attest job; the signer attests and publishes."""
    workflow = yaml.safe_load(installer_workflow_source)
    assert "attest" not in workflow["jobs"]
    sign = workflow["jobs"]["sign"]
    assert sign["runs-on"] == "windows-2025"
    assert sign["permissions"]["attestations"] == "write"
    assert sign["permissions"]["id-token"] == "write"
    steps = sign["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Sign with Azure Trusted Signing") < names.index("Verify signed installer and record its digest")

    signing = next(step for step in steps if step.get("name") == "Sign with Azure Trusted Signing")
    # FAR-3126: the signing folder holds only the installer executable, so the
    # azure/trusted-signing-action parameters stay identical to the verifier and
    # canary workflows (no files-folder-filter).
    assert "files-folder-filter" not in signing["with"]
    assert signing["with"]["files-folder"] == r"${{ runner.temp }}\\native-installer"
    for product_workflow in ("verifier-binaries.yml", "signing-canary.yml"):
        document = yaml.safe_load((repo_root / ".github" / "workflows" / product_workflow).read_text(encoding="utf-8"))
        product_steps = [step for job in document["jobs"].values() for step in (job.get("steps") or [])]
        product_sign = next(step for step in product_steps if str(step.get("uses", "")).startswith("Azure/trusted-signing-action@"))
        assert "files-folder-filter" not in product_sign["with"]
        assert signing["with"].keys() == product_sign["with"].keys()

    downloads = [step for step in steps if str(step.get("uses", "")).startswith("actions/download-artifact@")]
    unsigned = [step for step in downloads if step["with"]["name"] == "windows-installer-unsigned-${{ inputs.version }}"]
    manifest_downloads = [step for step in downloads if step["with"]["name"] == "windows-installer-manifest-${{ inputs.version }}"]
    assert len(unsigned) == 1
    assert unsigned[0]["with"]["path"] == r"${{ runner.temp }}\native-installer"
    assert len(manifest_downloads) == 1
    assert manifest_downloads[0]["with"]["path"] == r"${{ runner.temp }}\installer-manifest"

    digest_step = next(step for step in steps if step.get("name") == "Verify signed installer and record its digest")
    assert "Add-Member -NotePropertyName installer" in digest_step["run"]
    assert "Add-Member -NotePropertyName installer_sha256" in digest_step["run"]
    assert "Add-Member -NotePropertyName signature" in digest_step["run"]
    assert "kind = 'authenticode'" in digest_step["run"]
    assert "signed = $true" in digest_step["run"]
    assert "Get-FileHash -Algorithm SHA256" in digest_step["run"]
    assert "Join-Path (Join-Path $env:RUNNER_TEMP 'installer-manifest') 'windows-installer-manifest.json'" in digest_step["run"]
    assert "Join-Path $output 'windows-installer-manifest.json'" in digest_step["run"]

    attest_step = next(step for step in steps if str(step.get("uses", "")).startswith("actions/attest-build-provenance@"))
    assert attest_step["with"]["subject-path"] == "${{ runner.temp }}/native-installer/farna-control-*-windows-amd64.exe"
    upload = next(step for step in steps if step.get("name") == "Upload attested Windows installer")
    assert upload["with"]["name"] == "windows-installer-${{ inputs.version }}"
    assert names.index("Verify signed installer and record its digest") < names.index("Upload attested Windows installer")


def test_installer_provenance_manifest_carries_payload_and_toolchain(installer_workflow_source: str) -> None:
    """FAR-3126: the installer manifest embeds the attested payload manifest + toolchain."""
    workflow = yaml.safe_load(installer_workflow_source)
    build_steps = workflow["jobs"]["build"]["steps"]
    write_step = next(step for step in build_steps if step.get("name") == "Write installer provenance manifest")
    assert write_step["if"] == "${{ inputs.mode != 'dry-run' }}"
    script = write_step["run"]
    for expected in (
        "windows-installer-provenance-v1",
        "windows-native-payload\\manifest.json",
        "attestation_verified = $true",
        "VERIFIED_PAYLOAD_SHA256",
        "windows-installer-manifest.json",
        "inno_setup_version = $innoVersion",
        "inno_setup_sha256 = $innoSha256",
        "inno_setup",
        "msvc_toolset = $payloadToolchain.msvc_toolset",
        "python = $payloadToolchain.python",
        "node = $payloadToolchain.node",
        "uv = $payloadToolchain.uv",
        "runner_label = 'windows-2025'",
        "image_os = $imageOs",
        "image_version = $imageVersion",
    ):
        assert expected in script, expected
    # FAR-3126: the manifest is written to its own directory, outside the folder
    # the signing step signs, and uploaded as a separate artifact.
    assert "Join-Path $env:RUNNER_TEMP 'installer-manifest'" in script
    assert "$manifestPath = Join-Path $manifestDir 'windows-installer-manifest.json'" in script
    unsigned_upload = next(step for step in build_steps if step.get("name") == "Upload unsigned Windows installer")
    assert unsigned_upload["with"]["path"] == r"${{ runner.temp }}\native-installer"
    manifest_upload = next(step for step in build_steps if step.get("name") == "Upload installer provenance manifest")
    assert manifest_upload["with"]["name"] == "windows-installer-manifest-${{ inputs.version }}"
    assert manifest_upload["with"]["path"] == r"${{ runner.temp }}\installer-manifest"
    assert manifest_upload["with"]["if-no-files-found"] == "error"


def test_installer_manifest_records_release_identity_fields(installer_workflow_source: str) -> None:
    """FAR-3124: the installer manifest carries version/commit_sha/installer_sha256 and program_files."""
    workflow = yaml.safe_load(installer_workflow_source)
    build_steps = workflow["jobs"]["build"]["steps"]
    write_step = next(step for step in build_steps if step.get("name") == "Write installer provenance manifest")
    script = write_step["run"]
    assert "git rev-parse HEAD" in script
    assert "commit_sha = $commitSha" in script
    assert "installer_sha256 = $installerSha256" in script
    assert "signed = $false" in script
    assert "program_files = $programFiles" in script
    assert "STAGED_LAUNCHER_REL" in script
    assert "STAGED_RUNTIME_MARKER_REL" in script
    assert "NOTICE: staged Windows bundle does not include manifest.json" in script
    # The build job records the unsigned installer; only the sign job adds signature.
    assert "signature" not in script
    stage = next(step for step in build_steps if step.get("name") == "Stage native Windows payload")
    stage_script = stage["run"]
    assert "STAGED_LAUNCHER_REL=$launcherRel" in stage_script
    assert "STAGED_RUNTIME_MARKER_REL=$runtimeMarkerRel" in stage_script


def test_inno_setup_is_pinned_with_version_and_digest_in_installer_workflow(installer_workflow_source: str, repo_root: Path) -> None:
    """FAR-3126: both installer jobs call the pinned helper, which verifies the hash before installing."""
    workflow = yaml.safe_load(installer_workflow_source)
    for job_name in ("compile-check", "build"):
        steps = [step for step in workflow["jobs"][job_name]["steps"] if step.get("name") == "Install pinned Inno Setup"]
        assert len(steps) == 1, job_name
        assert steps[0].get("shell") == "pwsh", job_name
        script = steps[0]["run"]
        assert ". ./scripts/windows/inno-setup.ps1" in script, job_name
        assert "Install-PinnedInnoSetup -PinsPath 'scripts/bundle-versions-windows.env'" in script, job_name
    helper = (repo_root / "scripts" / "windows" / "inno-setup.ps1").read_text(encoding="utf-8")
    for name in ("INNO_SETUP_VERSION", "INNO_SETUP_URL", "INNO_SETUP_SHA256"):
        assert f"-Name '{name}'" in helper, name
    assert "Get-FileHash -Algorithm SHA256" in helper
    assert "Start-Process -FilePath $installerPath" in helper
    assert "/VERYSILENT" in helper
    assert "Inno Setup version mismatch" in helper
    assert "choco install innosetup" not in helper
    assert "Add-Content -Path $env:GITHUB_PATH" in helper
    assert helper.index("Assert-InnoSetupInstallerDigest") < helper.index("Start-Process -FilePath $installerPath")
    # Every Windows runner in the installer workflow is pinned, never windows-latest.
    assert "windows-latest" not in installer_workflow_source
    for job_name in ("compile-check", "version-parity", "build", "sign"):
        assert workflow["jobs"][job_name]["runs-on"] == "windows-2025", job_name


def test_release_unified_embeds_windows_provenance_in_the_signed_manifest(release_workflow_source: str) -> None:
    """FAR-3126: the signed release manifest carries the native digests and toolchain."""
    workflow = yaml.safe_load(release_workflow_source)
    steps = workflow["jobs"]["final-release-manifest"]["steps"]
    build_step = next(step for step in steps if step.get("name") == "Build final signed manifest after every platform artifact")
    script = build_step["run"]
    assert "windows-installer-manifest.json" in script
    assert 'manifest_extras["windows_provenance"] = windows_manifest' in script
    assert "body.update(manifest_extras)" in script
    assert 'installer_entry.get("sha256") != digest(root / installer_name)' in script
    assert 'payload_entry.get("attestation_verified") is not True' in script
    assert "windows-installer-manifest.json carries no payload manifest digests/toolchain" in script
    # The manifest payload (and therefore windows_provenance) is inside the signed bytes.
    assert script.index("body.update(manifest_extras)") < script.index("payload = json.dumps(body, indent=2, sort_keys=True).encode()")


def test_payload_verify_helper_checks_digest_before_attestation() -> None:
    source = (Path(__file__).parents[4] / "scripts" / "windows" / "windows-payload-verify.ps1").read_text(encoding="utf-8")
    assert source.index("$actual -ne $expected") < source.index("gh attestation verify")
    assert "$expected -notmatch '^[a-f0-9]{64}$'" in source
    assert "if ($LASTEXITCODE -ne 0)" in source


def _payload_verify_script_path() -> Path:
    return Path(__file__).parents[4] / "scripts" / "windows" / "windows-payload-verify.ps1"


def _run_pwsh_command(script: str, *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    command = [POWERSHELL, "-NoProfile", "-NonInteractive"]
    if sys.platform == "win32":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-Command", script]
    environment = dict(os.environ)
    if env_extra:
        environment.update(env_extra)
    return subprocess.run(  # noqa: S603 - resolved PowerShell runs a fixed test script with isolated temp paths
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=environment,
    )


def _write_fake_gh(directory: Path, *, exit_code: int, record: Path) -> None:
    if sys.platform == "win32":
        path = directory / "gh.cmd"
        path.write_text(f'@echo off\r\necho %* > "{record}"\r\nexit /b {exit_code}\r\n', encoding="utf-8")
        return
    path = directory / "gh"
    path.write_text(f"#!/bin/sh\necho \"$*\" > '{record}'\nexit {exit_code}\n", encoding="utf-8")
    path.chmod(0o755)


def _payload_verify_env(fake_dir: Path) -> dict[str, str]:
    current = os.environ.get("PATH", "")
    return {"PATH": f"{fake_dir}{os.pathsep}{current}"}


@requires_powershell
def test_payload_verify_helper_accepts_matching_digest_and_verified_attestation(tmp_path: Path) -> None:
    verify_script = _payload_verify_script_path()
    archive = tmp_path / "windows-native-artifacts.zip"
    archive.write_bytes(b"payload bytes")
    digest = hashlib.sha256(b"payload bytes").hexdigest()
    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    record = tmp_path / "gh-call.txt"
    _write_fake_gh(fake_dir, exit_code=0, record=record)
    result = _run_pwsh_command(
        f". '{verify_script}'; Assert-WindowsPayloadVerified -ArchivePath '{archive}' -ExpectedSha256 '{digest}' -Repository 'farnalabs/farna-control'",
        env_extra=_payload_verify_env(fake_dir),
    )
    assert result.returncode == 0, result.stderr
    assert digest in result.stdout
    called = record.read_text(encoding="utf-8")
    assert "attestation verify" in called
    assert "--repo farnalabs/farna-control" in called


@requires_powershell
def test_payload_verify_helper_rejects_tampered_digest_without_attestation_call(tmp_path: Path) -> None:
    verify_script = _payload_verify_script_path()
    archive = tmp_path / "windows-native-artifacts.zip"
    archive.write_bytes(b"tampered bytes")
    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    record = tmp_path / "gh-call.txt"
    _write_fake_gh(fake_dir, exit_code=0, record=record)
    result = _run_pwsh_command(
        f". '{verify_script}'; Assert-WindowsPayloadVerified -ArchivePath '{archive}' -ExpectedSha256 '{'0' * 64}' -Repository 'farnalabs/farna-control'",
        env_extra=_payload_verify_env(fake_dir),
    )
    assert result.returncode != 0
    assert "digest mismatch" in result.stderr
    assert not record.exists()


@requires_powershell
def test_payload_verify_helper_rejects_malformed_expected_digest_and_failed_attestation(tmp_path: Path) -> None:
    verify_script = _payload_verify_script_path()
    archive = tmp_path / "windows-native-artifacts.zip"
    archive.write_bytes(b"payload bytes")
    digest = hashlib.sha256(b"payload bytes").hexdigest()
    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    record = tmp_path / "gh-call.txt"
    _write_fake_gh(fake_dir, exit_code=1, record=record)

    malformed = _run_pwsh_command(
        f". '{verify_script}'; Assert-WindowsPayloadVerified -ArchivePath '{archive}' -ExpectedSha256 'not-a-digest' -Repository 'farnalabs/farna-control'",
        env_extra=_payload_verify_env(fake_dir),
    )
    assert malformed.returncode != 0
    assert "payload_sha256 input is required" in malformed.stderr

    failed = _run_pwsh_command(
        f". '{verify_script}'; Assert-WindowsPayloadVerified -ArchivePath '{archive}' -ExpectedSha256 '{digest}' -Repository 'farnalabs/farna-control'",
        env_extra=_payload_verify_env(fake_dir),
    )
    assert failed.returncode != 0
    assert "gh attestation verify failed" in failed.stderr

    missing = _run_pwsh_command(
        f". '{verify_script}'; Assert-WindowsPayloadVerified -ArchivePath '{tmp_path / 'absent.zip'}' -ExpectedSha256 '{digest}' -Repository 'farnalabs/farna-control'",
        env_extra=_payload_verify_env(fake_dir),
    )
    assert missing.returncode != 0
    assert "is missing" in missing.stderr
