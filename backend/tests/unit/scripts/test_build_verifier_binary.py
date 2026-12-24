"""Static and behavioural contracts for the native verifier build (FAR-3262).

These checks are deliberately fast and offline: the real proof is the local
build and the per-platform workflow run. They pin the build entry, that the
PyInstaller spec packages the ONE canonical verifier script, that the reusable
workflow matrix covers all five supported targets and runs the golden-fixture
smoke on each, that the release approval gate is bound to
`verifier-release-approval` and the signing jobs to `verifier-release` (while
unsigned CI binds `verifier-ci`), that the verifier release is keyed by the
verifier's TOOL_VERSION
and built from an immutable SHA resolved once, and that code signing is
secret-gated with all-empty/warn-or-fail, partial/fail and complete/sign-and-
verify behaviour.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_verifier_binary.py"
SPEC = REPO_ROOT / "scripts" / "farna-verifier.spec"
WORKFLOW = WORKFLOWS_DIR / "verifier-binaries.yml"
CI_WORKFLOW = WORKFLOWS_DIR / "verifier-ci.yml"
RELEASE_WORKFLOW = WORKFLOWS_DIR / "verifier-release.yml"
PRODUCT_RELEASE_WORKFLOW = WORKFLOWS_DIR / "release-unified.yml"
SIGNING_CANARY_WORKFLOW = WORKFLOWS_DIR / "signing-canary.yml"
WINDOWS_INSTALLER_WORKFLOW = WORKFLOWS_DIR / "windows-installer.yml"
VERIFIER = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
CHECKSUM_SCRIPT = REPO_ROOT / "scripts" / "verify_release_checksums.sh"

EXPECTED_TARGETS = [
    ("ubuntu-24.04", "linux", "x86_64"),
    ("ubuntu-24.04-arm", "linux", "arm64"),
    ("macos-15", "macos", "arm64"),
    ("macos-15-intel", "macos", "x64"),
    ("windows-latest", "windows", "x64"),
]

WINDOWS_SECRETS = ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID")
MACOS_SECRETS = (
    "MACOS_DEVELOPER_ID_CERTIFICATE_P12",
    "MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD",
    "MACOS_NOTARY_API_KEY_P8",
    "MACOS_NOTARY_KEY_ID",
    "MACOS_NOTARY_ISSUER_ID",
)
EXPECTED_CALL_SECRETS = set(WINDOWS_SECRETS) | set(MACOS_SECRETS)
APPROVAL_ENVIRONMENT = "verifier-release-approval"
SIGNING_ENVIRONMENT = "verifier-release"
PYPI_ENVIRONMENT = "pypi"
ATTEST_ACTION_SHA = "4d101475d8b20a2381f78447822ac1eab6504dd8"
AZURE_LOGIN_ACTION_SHA = "dd104cccd42cbd608de2c6d3d0c5822097a29b4e"
TRUSTED_SIGNING_ACTION_SHA = "c7ab2a863ab5f9a846ddb8265964877ef296ee82"
PYPI_PUBLISH_ACTION_SHA = "7245906fb61fa33a13554f9d5fb856fe61758086"
SECRET_EXPRESSION = re.compile(r"\$\{\{\s*secrets\.([A-Z0-9_]+)\s*\}\}")


def _invented_secret_names() -> tuple[str, ...]:
    """The made-up signing secret names FAR-3448 removed, built from parts so a grep of the tests finds none."""
    return (
        "_".join(("WINDOWS", "CERT", "PFX", "BASE64")),
        "_".join(("WINDOWS", "CERT", "PASSWORD")),
        "_".join(("MACOS", "DEVELOPER", "ID", "P12", "BASE64")),
        "_".join(("MACOS", "DEVELOPER", "ID", "P12", "PASSWORD")),
        "_".join(("MACOS", "NOTARY", "APPLE", "ID")),
        "_".join(("MACOS", "NOTARY", "TEAM", "ID")),
        "_".join(("MACOS", "NOTARY", "PASSWORD")),
    )


def _load_build_module() -> Any:
    spec = importlib.util.spec_from_file_location("build_verifier_binary_under_test", BUILD_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_workflow(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _workflow() -> dict[str, Any]:
    return _load_workflow(WORKFLOW)


def _triggers(workflow: dict[str, Any] | None = None) -> dict[str, Any]:
    loaded = _workflow() if workflow is None else workflow
    # PyYAML parses the bare `on` key as True (YAML 1.1).
    triggers = loaded.get("on", loaded.get(True))
    assert isinstance(triggers, dict)
    return triggers


def _run_blocks(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run") or "") for step in job.get("steps") or [])


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in job.get("steps") or [] if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}, found {len(matches)}"
    return dict(matches[0])


def _step_names(job: dict[str, Any]) -> list[str]:
    return [str(step.get("name") or "") for step in job.get("steps") or []]


def _iter_strings(value: Any) -> Any:
    """Yield every scalar string in a parsed YAML document (comments excluded)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item)


def _parsed_strings(workflow: dict[str, Any]) -> list[str]:
    return list(_iter_strings(workflow))


def _secret_names(workflow: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for text in _parsed_strings(workflow):
        names.update(SECRET_EXPRESSION.findall(text))
    return names


def _product_workflow(name: str) -> dict[str, Any]:
    return _load_workflow(WORKFLOWS_DIR / name)


def _run_build_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(BUILD_SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _working_bash() -> str | None:
    """Return a bash that actually runs (the WSL stub on Windows does not)."""
    candidates: list[str] = []
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    for path in (
        "C:/Program Files/Git/bin/bash.exe",
        "C:/Program Files/Git/usr/bin/bash.exe",
    ):
        if Path(path).is_file() and path not in candidates:
            candidates.append(path)
    for candidate in candidates:
        try:
            probe = subprocess.run(  # noqa: S603 - fixed interpreter under test
                [candidate, "-c", "echo bash-ok"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except OSError:
            continue
        if probe.returncode == 0 and probe.stdout.strip() == "bash-ok":
            return candidate
    return None


def _release_recheck_steps() -> list[tuple[int, dict[str, Any]]]:
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    return [(index, dict(step)) for index, step in enumerate(release["steps"]) if "git ls-remote origin" in str(step.get("run") or "")]


_TAG_SCRIPT_TEMPLATE = '#!/usr/bin/env python3\nimport os\nfrom pathlib import Path\n\n_execution_marker = os.environ.get("VERIFIER_TAG_EXECUTION_MARKER")\nif _execution_marker:\n    Path(_execution_marker).write_text("executed", encoding="utf-8")\n\nTOOL_VERSION = "{version}"\n'


def _git_test_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for test git commands and workflow bash steps: fixed identity, no user config."""
    empty_config = tmp_path / "empty.gitconfig"
    if not empty_config.exists():
        empty_config.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": str(empty_config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Verifier Release Test",
        "GIT_AUTHOR_EMAIL": "verifier-release-test@example.invalid",
        "GIT_COMMITTER_NAME": "Verifier Release Test",
        "GIT_COMMITTER_EMAIL": "verifier-release-test@example.invalid",
    }
    if extra is not None:
        env.update(extra)
    return env


def _git(cwd: Path, tmp_path: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None, "git must be on PATH to build the release fixture repository"
    result = subprocess.run(  # noqa: S603 - resolved git executable driving a throwaway test repository
        [git, *args],
        cwd=str(cwd),
        env=_git_test_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, f"git {' '.join(args)} in {cwd}: {result.stderr}"
    return result.stdout.strip()


def _write_verifier_tree(work: Path, version: str) -> None:
    scripts = work / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "verify_evidence_pack.py").write_text(_TAG_SCRIPT_TEMPLATE.format(version=version), encoding="utf-8", newline="\n")
    shutil.copy2(BUILD_SCRIPT, scripts / "build_verifier_binary.py")


def _commit_verifier(work: Path, tmp_path: Path, version: str, message: str) -> str:
    _write_verifier_tree(work, version)
    _git(work, tmp_path, "add", "--", "scripts")
    _git(work, tmp_path, "commit", "-m", message)
    return _git(work, tmp_path, "rev-parse", "HEAD")


def _make_release_fixture(tmp_path: Path) -> dict[str, Any]:
    """A local origin repository plus a working clone of its main branch.

    main carries TOOL_VERSION 1.2.3 with the annotated tag verifier-v1.2.3; a
    branch that is not on main carries TOOL_VERSION 2.0.0 with the lightweight
    tag verifier-v2.0.0. Every verify_evidence_pack.py written here leaves a
    marker at $VERIFIER_TAG_EXECUTION_MARKER if it is ever executed.
    """
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, tmp_path, "init", "--initial-branch=main")
    main_sha = _commit_verifier(seed, tmp_path, "1.2.3", "main verifier 1.2.3")
    _git(seed, tmp_path, "tag", "-a", "verifier-v1.2.3", "-m", "verifier release 1.2.3", main_sha)

    _git(seed, tmp_path, "checkout", "-b", "offmain")
    off_main_sha = _commit_verifier(seed, tmp_path, "2.0.0", "off-main verifier 2.0.0")
    _git(seed, tmp_path, "tag", "verifier-v2.0.0", off_main_sha)
    _git(seed, tmp_path, "checkout", "main")

    origin = tmp_path / "origin.git"
    _git(tmp_path, tmp_path, "clone", "--bare", str(seed), str(origin))
    work = tmp_path / "work"
    _git(tmp_path, tmp_path, "clone", str(origin), str(work))
    return {"origin": origin, "work": work, "main_sha": main_sha, "off_main_sha": off_main_sha}


def _python3_shim_dir(tmp_path: Path) -> Path:
    shim_dir = tmp_path / "python3-bin"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "python3"
    python_exe = Path(sys.executable).as_posix()
    shim.write_text(f'#!/usr/bin/env bash\nexec "{python_exe}" "$@"\n', encoding="utf-8", newline="\n")
    return shim_dir


def _run_workflow_bash_step(
    tmp_path: Path,
    script: str,
    *,
    cwd: Path,
    extra_env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the workflow step")
    script_path = tmp_path / "workflow-step.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    shim_dir = _python3_shim_dir(tmp_path)
    path = str(shim_dir) + os.pathsep + os.environ.get("PATH", "")
    env = _git_test_env(tmp_path, {"PATH": path, **extra_env})
    return subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
        [bash, script_path.as_posix()],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _verify_version_step(name: str) -> dict[str, Any]:
    return _step_named(_load_workflow(RELEASE_WORKFLOW)["jobs"]["verify-version"], name)


def test_the_build_entry_and_spec_exist() -> None:
    """The build script, the PyInstaller spec and the canonical source are present."""
    assert VERIFIER.is_file()
    assert BUILD_SCRIPT.is_file()
    assert SPEC.is_file()
    assert WORKFLOW.is_file()
    assert CI_WORKFLOW.is_file()
    assert RELEASE_WORKFLOW.is_file()


def test_the_spec_packages_the_canonical_verifier_as_the_one_file_entry() -> None:
    """The spec's Analysis entry is scripts/verify_evidence_pack.py, named farna-verifier."""
    spec_text = SPEC.read_text(encoding="utf-8")
    assert 'SCRIPT = Path(SPECPATH).resolve() / "verify_evidence_pack.py"' in spec_text
    assert "[str(SCRIPT)]" in spec_text
    assert 'name="farna-verifier"' in spec_text
    assert "console=True" in spec_text
    assert 'excludes=["farna", "tkinter"]' in spec_text
    assert 'collect_dynamic_libs("cryptography")' in spec_text
    assert 'collect_submodules("cryptography")' in spec_text


def test_the_build_script_runs_pyinstaller_against_the_spec() -> None:
    """The build entry invokes PyInstaller on the spec and reports size and digest."""
    script_text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert '"scripts" / "farna-verifier.spec"' in script_text
    assert '"scripts" / "verify_evidence_pack.py"' in script_text
    assert '"-m",' in script_text
    assert '"PyInstaller"' in script_text
    assert "farna-verifier.exe" in script_text


def test_the_build_script_exposes_the_verifier_version_and_asset_names(tmp_path: Path) -> None:
    """The release workflows derive version and asset names from this one helper."""
    module = _load_build_module()

    # The target list is the build matrix contract, not an independent guess.
    assert tuple((os_name, arch) for _runner, os_name, arch in EXPECTED_TARGETS) == module.SUPPORTED_TARGETS

    # read_tool_version really reads TOOL_VERSION: prove it against a synthetic source.
    synthetic = tmp_path / "verifier.py"
    synthetic.write_text('X = 1\nTOOL_VERSION = "7.8.9"\n', encoding="utf-8")
    assert module.read_tool_version(synthetic) == "7.8.9"
    missing = tmp_path / "missing-version.py"
    missing.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="TOOL_VERSION not found"):
        module.read_tool_version(missing)

    # parse_tool_version parses the constant from TEXT only (it never executes
    # the text); this is how the release workflow reads a tag commit's script.
    assert module.parse_tool_version('X = 1\nTOOL_VERSION = "4.5.6"\n', "tag blob") == "4.5.6"
    with pytest.raises(SystemExit, match="TOOL_VERSION not found in <stdin>"):
        module.parse_tool_version("X = 1\n", "<stdin>")

    # The release tag helper matches TOOL_VERSION and refuses every mismatch form.
    assert module.check_release_version("verifier-v7.8.9", synthetic) == "7.8.9"
    assert module.check_release_version("7.8.9", synthetic) == "7.8.9"
    assert module.check_release_version("refs/tags/verifier-v7.8.9", synthetic) == "7.8.9"
    with pytest.raises(SystemExit, match="does not match TOOL_VERSION"):
        module.check_release_version("verifier-v9.9.9", synthetic)
    with pytest.raises(SystemExit, match="does not match TOOL_VERSION"):
        module.check_release_version("9.9.9", synthetic)
    with pytest.raises(SystemExit, match="must not be empty"):
        module.check_release_version("verifier-v", synthetic)

    # Deterministic platform-identifying names, with .exe only for Windows.
    assert module.executable_name("linux") == "farna-verifier"
    assert module.executable_name("macos") == "farna-verifier"
    assert module.executable_name("windows") == "farna-verifier.exe"
    with pytest.raises(SystemExit, match="unsupported target OS"):
        module.executable_name("solaris")
    assert module.release_asset_name("1.2.3", "linux", "x86_64") == "farna-verifier-1.2.3-linux-x86_64"
    assert module.release_asset_name("1.2.3", "linux", "arm64") == "farna-verifier-1.2.3-linux-arm64"
    assert module.release_asset_name("1.2.3", "macos", "arm64") == "farna-verifier-1.2.3-macos-arm64"
    assert module.release_asset_name("1.2.3", "macos", "x64") == "farna-verifier-1.2.3-macos-x64"
    assert module.release_asset_name("1.2.3", "windows", "x64") == "farna-verifier-1.2.3-windows-x64.exe"
    assert module.expected_release_assets("1.2.3") == [
        "farna-verifier-1.2.3-linux-x86_64",
        "farna-verifier-1.2.3-linux-arm64",
        "farna-verifier-1.2.3-macos-arm64",
        "farna-verifier-1.2.3-macos-x64",
        "farna-verifier-1.2.3-windows-x64.exe",
    ]

    # The CLI modes run without the build dependencies (PyInstaller/cryptography).
    version_run = _run_build_script("--print-version")
    assert version_run.returncode == 0, version_run.stderr
    printed_version = version_run.stdout.strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", printed_version), printed_version
    assert printed_version == module.read_tool_version()

    # --print-version-from-stdin parses TOOL_VERSION from TEXT on stdin and
    # never executes the text: the release workflow feeds it `git show`.
    stdin_run = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(BUILD_SCRIPT), "--print-version-from-stdin"],
        cwd=REPO_ROOT,
        input='X = 1\nTOOL_VERSION = "6.7.8"\n',
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert stdin_run.returncode == 0, stdin_run.stderr
    assert stdin_run.stdout.strip() == "6.7.8"
    stdin_missing = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(BUILD_SCRIPT), "--print-version-from-stdin"],
        cwd=REPO_ROOT,
        input="X = 1\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert stdin_missing.returncode != 0
    assert "TOOL_VERSION not found" in stdin_missing.stderr

    assets_run = _run_build_script("--print-release-assets")
    assert assets_run.returncode == 0, assets_run.stderr
    assets = assets_run.stdout.strip().splitlines()
    assert assets == module.expected_release_assets(printed_version)
    assert len(assets) == len(module.SUPPORTED_TARGETS)

    # The per-target modes derive the executable and asset names from the same
    # helper the build workflow calls.
    for os_name, arch in module.SUPPORTED_TARGETS:
        binary_run = _run_build_script("--print-binary-name", os_name)
        assert binary_run.returncode == 0, binary_run.stderr
        assert binary_run.stdout.strip() == module.executable_name(os_name)
        asset_run = _run_build_script("--print-asset-name", os_name, arch)
        assert asset_run.returncode == 0, asset_run.stderr
        assert asset_run.stdout.strip() == module.release_asset_name(printed_version, os_name, arch)
    unsupported = _run_build_script("--print-asset-name", "linux", "s390x")
    assert unsupported.returncode != 0
    assert "unsupported release target" in unsupported.stderr

    # The CLI modes are mutually exclusive.
    conflicting = _run_build_script("--print-version", "--print-release-assets")
    assert conflicting.returncode != 0
    assert "not allowed with argument" in conflicting.stderr


def test_the_release_tag_is_the_verifier_version_and_a_mismatch_fails() -> None:
    """Tag/version equality is enforced by the build script the release workflow calls.

    A verifier release is keyed by the verifier's own TOOL_VERSION, not the
    product version, so the check mode must accept the matching tag and FAIL on
    any mismatch - proved both in-process and through the CLI subprocess.
    """
    module = _load_build_module()
    version_run = _run_build_script("--print-version")
    assert version_run.returncode == 0, version_run.stderr
    version = version_run.stdout.strip()

    matching_tag = f"{module.RELEASE_TAG_PREFIX}{version}"
    matched = _run_build_script("--check-release-version", matching_tag)
    assert matched.returncode == 0, matched.stderr
    assert matched.stdout.strip() == version
    matched_ref = _run_build_script("--check-release-version", f"refs/tags/{matching_tag}")
    assert matched_ref.returncode == 0, matched_ref.stderr
    assert matched_ref.stdout.strip() == version
    matched_bare = _run_build_script("--check-release-version", version)
    assert matched_bare.returncode == 0, matched_bare.stderr
    assert matched_bare.stdout.strip() == version

    wrong_version = "0.0.0" if version != "0.0.0" else "9.9.9"
    mismatch = _run_build_script("--check-release-version", f"{module.RELEASE_TAG_PREFIX}{wrong_version}")
    assert mismatch.returncode != 0
    assert "does not match TOOL_VERSION" in mismatch.stderr

    # The release workflow has NO push (tag) trigger: a tag push would run the
    # workflow file as it exists at the tag commit, so an off-main tag commit
    # carrying an edited workflow would run its edited copy.
    triggers = _triggers(_load_workflow(RELEASE_WORKFLOW))
    assert "push" not in triggers
    assert module.RELEASE_TAG_PREFIX == "verifier-v"


def test_the_reusable_workflow_is_workflow_call_only_with_an_explicit_ref_and_signing_secrets() -> None:
    """No pull_request trigger; ref and require_signing are required, environment is conditional, no caller-sha fallback."""
    workflow = _workflow()
    triggers = _triggers(workflow)
    assert set(triggers) == {"workflow_call"}
    for forbidden in ("pull_request", "push", "workflow_dispatch"):
        assert forbidden not in triggers

    call = triggers["workflow_call"]
    inputs = call["inputs"]
    # The approval gate is separate; the signing environment is verifier-release
    # (main-only, no required reviewers). The reusable workflow binds
    # require_signing=true runs to it and require_signing=false runs to the
    # unprotected verifier-ci environment.
    assert set(inputs) == {"ref", "require_signing"}
    assert inputs["ref"]["required"] is True
    assert inputs["ref"]["type"] == "string"
    assert inputs["require_signing"]["required"] is True
    assert inputs["require_signing"]["type"] == "boolean"

    secrets = call["secrets"]
    # MINISIGN_SECRET_KEY is not part of the reusable workflow's secret set: the
    # release job reads it directly.
    assert set(secrets) == EXPECTED_CALL_SECRETS
    assert "MINISIGN_SECRET_KEY" not in secrets
    for name in EXPECTED_CALL_SECRETS:
        assert secrets[name]["required"] is False, f"{name} must stay optional so an absent credential warns rather than failing the call"

    job = workflow["jobs"]["build-and-smoke"]
    assert job["environment"] == {"name": "${{ inputs.require_signing && 'verifier-release' || 'verifier-ci' }}"}
    # No permissions declared anywhere in the reusable workflow: it inherits the
    # caller's granted permissions (release grants id-token: write; CI grants
    # contents: read only, so its Azure login/signing steps never run).
    assert "permissions" not in job
    assert "permissions" not in workflow
    checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["ref"] == "${{ inputs.ref }}"
    assert checkouts[0]["with"]["persist-credentials"] is False
    # No implicit fallback to the caller's sha anywhere in the reusable workflow
    # (parsed values only, so a comment cannot satisfy or break this).
    for text in _parsed_strings(workflow):
        assert "github.sha" not in text
        assert "inputs.ref ||" not in text


def test_the_ci_workflow_triggers_on_pr_and_push_paths_and_passes_no_secrets() -> None:
    """The PR/push gate calls the reusable workflow with no credentials and no environment or OIDC grant."""
    workflow = _load_workflow(CI_WORKFLOW)
    assert not _secret_names(workflow)

    triggers = _triggers(workflow)
    assert "pull_request" in triggers
    assert "push" in triggers
    for event in ("pull_request", "push"):
        paths = triggers[event]["paths"]
        assert "scripts/verify_evidence_pack.py" in paths
        assert "scripts/build_verifier_binary.py" in paths
        assert "scripts/farna-verifier.spec" in paths
    assert triggers["push"]["branches"] == ["main"]

    job = workflow["jobs"]["verifier-binaries"]
    assert job["uses"] == "./.github/workflows/verifier-binaries.yml"
    assert "secrets" not in job
    assert "environment" not in job
    assert job["with"] == {
        "ref": "${{ github.ref }}",
        "require_signing": False,
    }
    # PR CI never signs, so it does not grant id-token: write. The reusable
    # workflow's job permission is downgraded by a caller that does not grant it.
    assert job["permissions"] == {"contents": "read"}


def test_the_pr_path_passes_no_secrets_and_the_approval_gate_is_a_separate_job() -> None:
    """The PR path supplies NO secrets; one approval gate precedes the main-only reviewer-free signing environment."""
    ci_workflow = _load_workflow(CI_WORKFLOW)
    for job in ci_workflow["jobs"].values():
        assert isinstance(job, dict)
        assert "secrets" not in job
    assert not _secret_names(ci_workflow)

    release_workflow = _load_workflow(RELEASE_WORKFLOW)
    jobs = release_workflow["jobs"]

    # The approval gate: a lightweight job bound to verifier-release-approval,
    # with no secrets and no Azure/OIDC login.
    approve_job = jobs["approve"]
    assert approve_job["environment"] == APPROVAL_ENVIRONMENT
    assert approve_job["needs"] == "verify-version"
    assert approve_job["permissions"] == {"contents": "read"}
    assert "secrets" not in approve_job
    assert not _secret_names(approve_job)
    approve_uses = [str(step.get("uses", "")) for step in approve_job["steps"]]
    assert all("azure/login" not in uses for uses in approve_uses)
    assert all("id-token" not in str(key) for key in approve_job["permissions"])

    # The build call receives the resolved SHA and require_signing. A
    # reusable-workflow caller job cannot declare `environment`, so it passes the
    # secret names and the called build job declares verifier-release when
    # require_signing is true (FAR-3432).
    build_job = jobs["build"]
    assert set(build_job["needs"]) == {"verify-version", "approve"}
    assert build_job["secrets"] == {name: f"${{{{ secrets.{name} }}}}" for name in sorted(EXPECTED_CALL_SECRETS)}
    assert build_job["secrets"] != "inherit"
    assert build_job["with"] == {
        "ref": "${{ needs.verify-version.outputs.sha }}",
        "require_signing": True,
    }
    assert "environment" not in build_job["with"]
    assert "environment" not in build_job
    assert "uses" in build_job

    # The release job signs with the environment-scoped MINISIGN_SECRET_KEY, so
    # it declares verifier-release (main-only, no required reviewers, so it adds
    # no second approval prompt after approve).
    release_job = jobs["release"]
    assert set(release_job["needs"]) == {"verify-version", "approve", "build"}
    assert release_job["environment"] == SIGNING_ENVIRONMENT

    # The approval gate and the release job declare their separate environments;
    # the PyPI job declares its own product `pypi` environment.
    environments = {job_id: job["environment"] for job_id, job in jobs.items() if "environment" in job}
    assert environments == {
        "approve": APPROVAL_ENVIRONMENT,
        "release": SIGNING_ENVIRONMENT,
        "publish-pypi": PYPI_ENVIRONMENT,
    }

    # The reusable workflow's build job binds signed runs to verifier-release and
    # unsigned PR CI to the unprotected verifier-ci environment.
    build_and_smoke = _workflow()["jobs"]["build-and-smoke"]
    assert build_and_smoke["environment"] == {"name": "${{ inputs.require_signing && 'verifier-release' || 'verifier-ci' }}"}

    # verifier-ci passes no environment and never the protected one.
    ci_job = ci_workflow["jobs"]["verifier-binaries"]
    assert "environment" not in ci_job["with"]
    assert ci_job["with"]["require_signing"] is False


def test_the_workflow_matrix_covers_the_five_supported_targets() -> None:
    """All five OS/architecture targets build on their own runner."""
    matrix = _workflow()["jobs"]["build-and-smoke"]["strategy"]["matrix"]
    actual = [(entry["runner"], entry["os_name"], entry["arch"]) for entry in matrix["include"]]
    assert actual == EXPECTED_TARGETS


def test_the_workflow_runs_the_golden_fixture_smoke_on_every_target() -> None:
    """Each matrix job runs the five smoke checks against the frozen golden packs."""
    job = _workflow()["jobs"]["build-and-smoke"]
    runs = _run_blocks(job)
    assert "backend/tests/fixtures/evidence_packs" in runs
    assert "public_key.pem" in runs
    assert '"valid": 0' in runs
    assert '"tampered": 1' in runs
    assert '"outcome_not_verified": 4' in runs
    assert 'run(["--help"])' in runs
    assert 'run(["--self-check"])' in runs
    assert '"--expect-digest"' in runs
    assert '"0" * 64' in runs
    assert "TemporaryDirectory" in runs
    assert "shutil.copy2" in runs


def test_the_smoke_runs_after_signing_so_a_broken_signed_binary_fails_the_job() -> None:
    """The signed binary is what gets smoke-tested, not the unsigned build."""
    job = _workflow()["jobs"]["build-and-smoke"]
    names = _step_names(job)
    smoke = names.index("Run the five golden-fixture smoke checks")
    windows_sign = names.index("Sign the Windows binary with Azure Trusted Signing")
    windows_verify = names.index("Verify the Windows Authenticode signature")
    macos_sign = names.index("Sign and notarize the macOS binary and verify signature and notarization")
    assert windows_sign < windows_verify < smoke
    assert macos_sign < smoke


def test_the_job_timeout_leaves_room_for_notarization_latency() -> None:
    """The macOS legs get 180 minutes: 90m notarytool --wait + 45m info poll + build/sign/smoke margin."""
    job = _workflow()["jobs"]["build-and-smoke"]
    assert job["timeout-minutes"] == "${{ matrix.timeout_minutes }}"
    entries = job["strategy"]["matrix"]["include"]
    for entry in entries:
        assert isinstance(entry["timeout_minutes"], int)
        if entry["os_name"] == "macos":
            # 90m --wait + 45m poll budget (2700s) plus margin for build/sign/smoke.
            assert entry["timeout_minutes"] == 180
        else:
            assert entry["timeout_minutes"] <= 60
    assert len([entry for entry in entries if entry["os_name"] == "macos"]) == 2


def test_the_workflow_names_each_release_asset_and_checksum_deterministically() -> None:
    """The built executable is renamed to the release asset name, then checksummed."""
    job = _workflow()["jobs"]["build-and-smoke"]
    runs = _run_blocks(job)
    assert 'version="$(python scripts/build_verifier_binary.py --print-version)"' in runs
    assert 'echo "version=${version}" >> "$GITHUB_OUTPUT"' in runs
    # Both the executable name and the asset name are derived from the helper,
    # not re-implemented in shell.
    assert 'built_name="$(python scripts/build_verifier_binary.py --print-binary-name "${ASSET_OS}")"' in runs
    assert 'asset="$(python scripts/build_verifier_binary.py --print-asset-name "${ASSET_OS}" "${ASSET_ARCH}")"' in runs
    assert 'asset="farna-verifier-${VERIFIER_VERSION}' not in runs
    assert 'built="${built}.exe"' not in runs
    assert 'asset="${asset}.exe"' not in runs
    assert 'mv -- "$built" "dist/release/${asset}"' in runs
    assert 'echo "BINARY_PATH=dist/release/${asset}"' in runs
    assert 'checksum_file.write_text(f"{digest}  {asset}\\n"' in runs
    assert ".sha256" in runs
    upload = _step_named(job, "Upload the verifier binary and checksum")
    assert upload["with"]["name"] == ("farna-verifier-${{ steps.version.outputs.version }}-${{ matrix.os_name }}-${{ matrix.arch }}")
    assert upload["with"]["path"] == "dist/release/*"
    assert upload["with"]["if-no-files-found"] == "error"


def test_the_signing_steps_are_gated_on_their_secret_groups_in_three_cases() -> None:
    """Windows and macOS signing: all-empty warns, partial fails, complete signs and verifies."""
    workflow = _workflow()
    job = workflow["jobs"]["build-and-smoke"]
    assert _secret_names(workflow) == EXPECTED_CALL_SECRETS

    gate = _step_named(job, "Gate the Windows signing credentials")
    assert gate["id"] == "windows-signing-gate"
    assert gate["if"] == "matrix.os_name == 'windows'"
    assert gate["shell"] == "pwsh"
    assert gate["env"] == {
        "AZURE_CLIENT_ID": "${{ secrets.AZURE_CLIENT_ID }}",
        "AZURE_TENANT_ID": "${{ secrets.AZURE_TENANT_ID }}",
        "AZURE_SUBSCRIPTION_ID": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
        "REQUIRE_SIGNING": "${{ inputs.require_signing }}",
    }
    gate_script = gate["run"]
    assert "$required = @('AZURE_CLIENT_ID', 'AZURE_TENANT_ID', 'AZURE_SUBSCRIPTION_ID')" in gate_script
    # Case 1 - the WHOLE Windows group is empty: require_signing true fails
    # loudly; require_signing false warns loudly and continues unsigned. Slice
    # the two arms separately so swapping error/warning fails the test.
    all_empty_open = "if ($present.Count -eq 0) {"
    assert all_empty_open in gate_script
    partial_open = "if ($missing.Count -gt 0) {"
    assert partial_open in gate_script
    all_empty_branch = gate_script[gate_script.index(all_empty_open) + len(all_empty_open) : gate_script.index(partial_open)]
    true_arm_open = "if ($env:REQUIRE_SIGNING -eq 'true') {"
    assert true_arm_open in all_empty_branch
    true_start = all_empty_branch.index(true_arm_open)
    true_arm_end = all_empty_branch.index("exit 1", true_start) + len("exit 1")
    true_arm = all_empty_branch[true_start:true_arm_end]
    warning_arm = all_empty_branch[true_arm_end:]
    assert "::error::" in true_arm
    assert "require_signing is true" in true_arm
    assert "exit 1" in true_arm
    assert "::warning::" not in true_arm
    assert "sign=false" not in true_arm
    assert "exit 0" not in true_arm
    assert "::warning::" in warning_arm
    assert "require_signing is false" in warning_arm
    assert "UNSIGNED" in warning_arm
    assert "sign=false" in warning_arm
    assert "exit 0" in warning_arm
    assert "::error::" not in warning_arm
    assert "exit 1" not in warning_arm
    # Case 2 - ANY secret present but the group incomplete: fail loudly.
    partial_start = gate_script.index(partial_open)
    partial_end = gate_script.index("Add-Content -Path $env:GITHUB_OUTPUT -Value 'sign=true'", partial_start)
    partial_branch = gate_script[partial_start:partial_end]
    assert "::error::" in partial_branch
    assert "incomplete" in partial_branch
    assert "exit 1" in partial_branch
    assert "::warning::" not in partial_branch
    assert "sign=true" not in partial_branch
    # Case 3 - complete: emit sign=true for the login/sign/verify steps.
    assert "sign=true" in gate_script

    login = _step_named(job, "Log in to Azure (OIDC)")
    sign = _step_named(job, "Sign the Windows binary with Azure Trusted Signing")
    verify = _step_named(job, "Verify the Windows Authenticode signature")
    expected_condition = "matrix.os_name == 'windows' && steps.windows-signing-gate.outputs.sign == 'true'"
    assert login["if"] == expected_condition
    assert sign["if"] == expected_condition
    assert verify["if"] == expected_condition
    assert str(login["uses"]).startswith(f"azure/login@{AZURE_LOGIN_ACTION_SHA}")
    assert login["with"] == {
        "client-id": "${{ secrets.AZURE_CLIENT_ID }}",
        "tenant-id": "${{ secrets.AZURE_TENANT_ID }}",
        "subscription-id": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
    }
    assert str(sign["uses"]).startswith(f"Azure/trusted-signing-action@{TRUSTED_SIGNING_ACTION_SHA}")
    assert sign["with"] == {
        "endpoint": "https://eus.codesigning.azure.net/",
        "signing-account-name": "farnasigning",
        "certificate-profile-name": "farna-public-trust",
        "files-folder": "dist/release",
        "file-digest": "SHA256",
        "timestamp-rfc3161": "http://timestamp.acs.microsoft.com",
        "timestamp-digest": "SHA256",
    }
    assert verify["shell"] == "pwsh"
    verify_script = verify["run"]
    assert "Get-AuthenticodeSignature -LiteralPath $binary" in verify_script
    assert "if ($signature.Status -ne 'Valid')" in verify_script
    assert "SignerCertificate" in verify_script
    assert "throw" in verify_script

    names = _step_names(job)
    assert names.index("Gate the Windows signing credentials") < names.index("Log in to Azure (OIDC)")
    assert names.index("Log in to Azure (OIDC)") < names.index("Sign the Windows binary with Azure Trusted Signing")
    assert names.index("Sign the Windows binary with Azure Trusted Signing") < names.index("Verify the Windows Authenticode signature")
    # Parsed-step negatives: comments must not be able to satisfy or break them.
    parsed_texts = _parsed_strings(workflow)
    for token in ("Import-PfxCertificate", "signtool", "BEGIN CERTIFICATE", "BEGIN PRIVATE KEY"):
        assert all(token not in text for text in parsed_texts)

    macos = _step_named(job, "Sign and notarize the macOS binary and verify signature and notarization")
    assert macos["if"] == "matrix.os_name == 'macos'"
    assert macos["shell"] == "bash"
    assert macos["env"] == {
        **{name: f"${{{{ secrets.{name} }}}}" for name in MACOS_SECRETS},
        "REQUIRE_SIGNING": "${{ inputs.require_signing }}",
    }
    mac_script = macos["run"]

    # Case 1 - the WHOLE macOS group is empty: require_signing true fails
    # loudly; require_signing false warns loudly and continues unsigned.
    assert "macos_secrets=(MACOS_DEVELOPER_ID_CERTIFICATE_P12 MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD MACOS_NOTARY_API_KEY_P8 MACOS_NOTARY_KEY_ID MACOS_NOTARY_ISSUER_ID)" in mac_script
    all_empty_mac = 'if [ "$has_any" -eq 0 ]; then'
    assert all_empty_mac in mac_script
    mac_empty_start = mac_script.index(all_empty_mac)
    mac_empty_branch = mac_script[mac_empty_start : mac_script.index('for name in "${macos_secrets[@]}"; do', mac_empty_start)]
    required_open = 'if [ "${REQUIRE_SIGNING}" = "true" ]; then'
    assert required_open in mac_empty_branch
    required_start = mac_empty_branch.index(required_open)
    required_end = mac_empty_branch.index("exit 1", required_start) + len("exit 1")
    required_mac = mac_empty_branch[required_start:required_end]
    warning_mac = mac_empty_branch[required_end:]
    assert "::error::" in required_mac
    assert "require_signing is true" in required_mac
    assert "exit 1" in required_mac
    assert "::warning::" not in required_mac
    assert "exit 0" not in required_mac
    assert "::warning::" in warning_mac
    assert "require_signing is false" in warning_mac
    assert "UNSIGNED and NOT NOTARIZED" in warning_mac
    assert "exit 0" in warning_mac
    assert "::error::" not in warning_mac
    assert "exit 1" not in warning_mac

    # Case 2 - ANY secret present but the group incomplete: fail loudly.
    assert 'for name in "${macos_secrets[@]}"; do' in mac_script
    partial_loop = mac_script.rindex('for name in "${macos_secrets[@]}"; do')
    partial_mac = mac_script[partial_loop : mac_script.index("done", partial_loop)]
    assert "::error::" in partial_mac
    assert "incomplete" in partial_mac
    assert "exit 1" in partial_mac
    assert "::warning::" not in partial_mac
    assert "exit 0" not in partial_mac

    # Case 3 - complete: sign with the entitlements and hardened runtime, add the
    # temporary keychain to the search list and pass --keychain, verify, notarize
    # with the notary API key.
    assert "com.apple.security.cs.disable-library-validation" in mac_script
    assert 'security list-keychains -d user -s "$keychain"' in mac_script
    assert '--entitlements "$entitlements"' in mac_script
    assert "--options runtime" in mac_script
    assert '--keychain "$keychain"' in mac_script
    assert '--sign "$identity"' in mac_script
    assert 'codesign --verify --strict --verbose=2 "$binary"' in mac_script
    assert "codesign -d --entitlements :-" in mac_script
    assert "disable-library-validation" in mac_script
    assert "grep -q '^Authority=Developer ID Application: '" in mac_script
    assert "grep -q 'flags=.*runtime'" in mac_script
    assert "grep -q '^Timestamp='" in mac_script
    assert "ditto -c -k" in mac_script
    assert "xcrun notarytool submit" in mac_script
    assert '--key "$notary_key"' in mac_script
    assert '--key-id "$MACOS_NOTARY_KEY_ID"' in mac_script
    assert '--issuer "$MACOS_NOTARY_ISSUER_ID"' in mac_script
    assert "--apple-id" not in mac_script
    assert "--team-id" not in mac_script
    assert "--password" not in mac_script
    # Notarization budget mirrors macos-installer.yml: --wait --timeout 90m, and
    # a --wait timeout is PENDING polled via notarytool info for 2700s (45m).
    assert "--wait --timeout 90m --output-format json" in mac_script
    assert "NOTARY_POLL_BUDGET=2700" in mac_script
    assert "wait_timed_out" in mac_script
    assert 'xcrun notarytool info "$submission_id"' in mac_script
    assert 'if [ "$status" != "Accepted" ]' in mac_script
    assert 'security import "$p12" -P "$MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD"' in mac_script
    assert 'chmod 600 "$notary_key"' in mac_script
    # The P12 and notary key are decoded from environment variables inside a
    # script, never passed on a command line (the base64 blobs are read from
    # os.environ).
    assert 'os.environ["MACOS_DEVELOPER_ID_CERTIFICATE_P12"]' in mac_script
    assert 'os.environ["MACOS_NOTARY_API_KEY_P8"]' in mac_script
    assert '"$MACOS_DEVELOPER_ID_CERTIFICATE_P12"' not in mac_script
    assert '"$MACOS_NOTARY_API_KEY_P8"' not in mac_script

    # No secret literal is hard-coded: every secret-bearing env value is an expression.
    for step in (gate, macos):
        for key, value in step["env"].items():
            if key == "REQUIRE_SIGNING":
                assert value == "${{ inputs.require_signing }}"
                continue
            assert re.fullmatch(r"\$\{\{ secrets\.[A-Z0-9_]+ \}\}", value), value


def test_no_invented_signing_secret_names_remain_in_the_verifier_workflows() -> None:
    """FAR-3448: the verifier workflows read only the repository's existing signing secret names."""
    invented = _invented_secret_names()
    allowed = EXPECTED_CALL_SECRETS | {"MINISIGN_SECRET_KEY", "PYPI_TOKEN"}
    for path in (WORKFLOW, CI_WORKFLOW, RELEASE_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        for name in invented:
            assert name not in text, f"{path.name} references the invented signing secret {name}"
        document = _load_workflow(path)
        referenced = _secret_names(document)
        unexpected = referenced - allowed
        assert not unexpected, f"{path.name} references unexpected secret(s): {sorted(unexpected)}"
    binaries_secrets = _secret_names(_workflow())
    release_secrets = _secret_names(_load_workflow(RELEASE_WORKFLOW))
    for name in EXPECTED_CALL_SECRETS:
        assert name in binaries_secrets
        assert name in release_secrets


def test_the_release_workflow_has_no_push_trigger_and_dispatches_from_main_with_a_required_version_input() -> None:
    """A trusted workflow definition: dispatch only, from the default branch, with a required version input."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    triggers = _triggers(workflow)

    # A `push: tags` trigger (or a dispatch on a tag ref) runs the workflow file
    # AS IT EXISTS AT THAT REF, so an off-main tag commit carrying an edited
    # workflow file would run its edited copy and no in-workflow gate could
    # stop it. The release is therefore dispatch-only from the default branch.
    assert "push" not in triggers, "verifier-release.yml must NOT declare a push trigger: a verifier-v* tag push would run the workflow file at the tag commit"
    assert set(triggers) == {"workflow_dispatch"}

    dispatch = triggers["workflow_dispatch"]
    assert isinstance(dispatch, dict)
    inputs = dispatch["inputs"]
    assert set(inputs) == {"version"}
    version_input = inputs["version"]
    assert version_input["required"] is True, "the version dispatch input must be required"
    assert version_input["type"] == "string"
    assert str(version_input["description"]).strip()

    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    # The version input is consumed via an env variable, never interpolated into
    # a shell script; the dispatch ref check fails closed on anything but main.
    assert "REQUESTED_VERSION: ${{ inputs.version }}" in text
    assert "REF: ${{ github.ref }}" in text
    assert "refs/heads/main" in text

    # Concurrency is keyed per NORMALISED version at job level (the version is
    # normalised inside verify-version, so the raw input cannot be the key) and
    # is never cancellable: a release must never be cancelled by a later run
    # for the same version.
    assert "concurrency" not in workflow
    build_concurrency = workflow["jobs"]["build"]["concurrency"]
    release_concurrency = workflow["jobs"]["release"]["concurrency"]
    for job_concurrency in (build_concurrency, release_concurrency):
        assert job_concurrency["cancel-in-progress"] is False
        assert "needs.verify-version.outputs.version" in str(job_concurrency["group"])
        assert "ref_name" not in str(job_concurrency["group"])
        assert str(job_concurrency["group"]).startswith("verifier-release-")
    assert build_concurrency["group"] != release_concurrency["group"], "build and release must not share a concurrency group within one run"

    ci_concurrency = _load_workflow(CI_WORKFLOW)["concurrency"]
    assert str(ci_concurrency["group"]).startswith("verifier-ci-")
    assert ci_concurrency["cancel-in-progress"] is True
    assert ci_concurrency["group"] != build_concurrency["group"]
    assert ci_concurrency["group"] != release_concurrency["group"]

    # The reusable workflow itself carries no concurrency group that could share
    # a cancel-with-the-caller group.
    assert "concurrency" not in _workflow()


def test_a_dispatch_from_a_non_main_ref_fails_closed_and_the_version_input_is_required_and_normalised(tmp_path: Path) -> None:
    """Only a workflow_dispatch from refs/heads/main with a valid version input may proceed."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    step = _step_named(job, "Validate the dispatch ref and the requested version")
    assert step["id"] == "request"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert step["env"]["REF"] == "${{ github.ref }}"
    assert step["env"]["REQUESTED_VERSION"] == "${{ inputs.version }}"
    script = step["run"]
    assert "refs/heads/main" in script

    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the dispatch-ref validation")
    script_path = tmp_path / "request.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")

    def run(event_name: str, ref: str, version: str, output_name: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        output = tmp_path / output_name
        result = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
            [bash, script_path.as_posix()],
            env={
                **os.environ,
                "EVENT_NAME": event_name,
                "REF": ref,
                "REQUESTED_VERSION": version,
                "GITHUB_OUTPUT": output.as_posix(),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return result, output

    for index, ref in enumerate(("refs/tags/verifier-v1.2.3", "refs/heads/feature", "refs/pull/12/merge")):
        refused, refused_output = run("workflow_dispatch", ref, "1.2.3", f"refused-{index}.txt")
        assert refused.returncode != 0, f"a dispatch from {ref} must fail closed"
        combined = refused.stdout + refused.stderr
        assert "refs/heads/main" in combined
        assert ref in combined
        assert not refused_output.exists(), "a refused dispatch must not write any output"

    wrong_event, wrong_event_output = run("push", "refs/heads/main", "1.2.3", "wrong-event.txt")
    assert wrong_event.returncode != 0, "a non-workflow_dispatch event must fail closed"
    assert "workflow_dispatch" in wrong_event.stdout + wrong_event.stderr
    assert not wrong_event_output.exists()

    for index, raw in enumerate(("", "   ", "verifier-v")):
        empty, empty_output = run("workflow_dispatch", "refs/heads/main", raw, f"empty-{index}.txt")
        assert empty.returncode != 0, f"version input {raw!r} must be refused"
        assert "required" in empty.stdout + empty.stderr
        assert not empty_output.exists()

    for index, raw in enumerate(("not-a-version", "1.2", "verifier-v1.2", "refs/tags/verifier-v1.2.3")):
        malformed, malformed_output = run("workflow_dispatch", "refs/heads/main", raw, f"malformed-{index}.txt")
        assert malformed.returncode != 0, f"version input {raw!r} must be refused"
        assert "bare semver" in malformed.stdout + malformed.stderr
        assert not malformed_output.exists()

    accepted_cases = (("1.2.3", "1.2.3"), ("verifier-v1.2.3", "1.2.3"), ("  verifier-v1.2.3  ", "1.2.3"), ("1.2.3-rc1", "1.2.3-rc1"))
    for index, (raw, expected) in enumerate(accepted_cases):
        accepted, accepted_output = run("workflow_dispatch", "refs/heads/main", raw, f"accepted-{index}.txt")
        assert accepted.returncode == 0, accepted.stdout + accepted.stderr
        written = accepted_output.read_text(encoding="utf-8")
        assert f"version={expected}" in written
        assert f"tag=verifier-v{expected}" in written


def test_the_release_workflow_resolves_and_proves_the_tag_before_checking_it_out_and_passes_the_sha_on() -> None:
    """verify-version resolves the tag with git, reads its TOOL_VERSION as text, proves ancestry, then checks it out."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    assert job["timeout-minutes"] > 0, "verify-version needs a bounded timeout"
    assert job["outputs"]["version"] == "${{ steps.check.outputs.version }}"
    assert job["outputs"]["sha"] == "${{ steps.resolve.outputs.sha }}"
    assert "ref" not in job["outputs"]
    names = _step_names(job)

    request_name = "Validate the dispatch ref and the requested version"
    main_checkout_name = "Check out the dispatched default-branch commit"
    resolve_name = "Resolve the tag commit and read its TOOL_VERSION without running tag code"
    ancestry_name = "Prove the tag commit is reachable from origin/main"
    tag_checkout_name = "Check out the verified tag commit"
    check_name = "Assert TOOL_VERSION and require the committed signing key"
    request_index = names.index(request_name)
    main_checkout_index = names.index(main_checkout_name)
    resolve_index = names.index(resolve_name)
    ancestry_index = names.index(ancestry_name)
    tag_checkout_index = names.index(tag_checkout_name)
    check_index = names.index(check_name)

    # Ordering: validate -> check out the default-branch tree -> resolve the tag
    # with git and read TOOL_VERSION as text -> prove ancestry -> check out the
    # tag SHA -> run the repository helper.
    assert request_index == 0
    assert request_index < main_checkout_index < resolve_index < ancestry_index < tag_checkout_index < check_index

    checkouts = [(index, step) for index, step in enumerate(job["steps"]) if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 2
    main_checkout = checkouts[0][1]
    assert checkouts[0][0] == main_checkout_index
    # The first checkout is the dispatched default-branch commit (the trusted
    # tree): it names no ref (so it is the dispatched commit, never a tag ref)
    # and fetches full history so the tag commit's tree can be read with git show.
    assert "ref" not in (main_checkout.get("with") or {}), "the first checkout must be the dispatched default-branch commit, not a tag ref"
    assert main_checkout["with"]["persist-credentials"] is False
    assert main_checkout["with"]["fetch-depth"] == 0
    tag_checkout = checkouts[1][1]
    assert checkouts[1][0] == tag_checkout_index
    assert tag_checkout_index > ancestry_index, "the tag commit must not be checked out before the ancestry gate has run"
    assert tag_checkout["with"]["ref"] == "${{ steps.resolve.outputs.sha }}"
    assert "refs/tags" not in str(tag_checkout["with"]["ref"])
    assert tag_checkout["with"]["persist-credentials"] is False

    resolve = _step_named(job, resolve_name)
    assert resolve["id"] == "resolve"
    assert resolve["env"]["TAG"] == "${{ steps.request.outputs.tag }}"
    assert resolve["env"]["VERSION"] == "${{ steps.request.outputs.version }}"
    assert "GITHUB_TOKEN" not in (resolve.get("env") or {}), "the resolve step needs no token"
    resolve_script = resolve["run"]
    # The tag is resolved with git ONLY: peeled ^{} with a lightweight fallback.
    assert 'sha="$(git ls-remote origin "refs/tags/${tag}^{}" | awk \'{print $1}\')"' in resolve_script
    assert 'sha="$(git ls-remote origin "refs/tags/${tag}" | awk \'{print $1}\')"' in resolve_script
    assert "does not exist on origin" in resolve_script
    # TOOL_VERSION is read from the tag commit's blob with `git show` and parsed
    # as text by the trusted main-checkout helper.
    assert 'git show "${sha}:scripts/verify_evidence_pack.py"' in resolve_script
    assert "python3 scripts/build_verifier_binary.py --print-version-from-stdin" in resolve_script
    assert 'if [ "$tag_version" != "$version" ]' in resolve_script
    assert "TOOL_VERSION ${tag_version}" in resolve_script
    assert "not been checked out or executed" in resolve_script
    assert 'echo "sha=${sha}"' in resolve_script
    # Nothing from the tag commit is executed here.
    assert "python3 scripts/verify_evidence_pack.py" not in resolve_script
    assert "bash scripts/verify_evidence_pack.py" not in resolve_script
    assert "./scripts/verify_evidence_pack.py" not in resolve_script
    assert "git checkout" not in resolve_script
    assert "git switch" not in resolve_script

    ancestry = _step_named(job, ancestry_name)
    assert ancestry["id"] == "ancestry"
    assert ancestry["env"]["TAG"] == "${{ steps.request.outputs.tag }}"
    assert ancestry["env"]["SHA"] == "${{ steps.resolve.outputs.sha }}"
    assert ancestry["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    ancestry_script = ancestry["run"]
    # The token reaches git through environment-based config, never `-c` on the
    # argv (where it would be visible in the process list).
    assert "git -c" not in ancestry_script
    assert "export GIT_CONFIG_COUNT=1" in ancestry_script
    assert "export GIT_CONFIG_KEY_0=http.extraheader" in ancestry_script
    assert 'export GIT_CONFIG_VALUE_0="${token_header}"' in ancestry_script
    assert "unset GITHUB_TOKEN token_header" in ancestry_script
    assert "fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main" in ancestry_script
    assert "unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0" in ancestry_script
    assert 'git merge-base --is-ancestor "$sha" refs/remotes/origin/main' in ancestry_script
    assert "not reachable from origin/main" in ancestry_script
    assert "build_verifier_binary.py" not in ancestry_script
    assert "python" not in ancestry_script
    # The GitHub token is confined to the single step that fetches main.
    token_steps = [str(step.get("name")) for step in job["steps"] if "GITHUB_TOKEN" in (step.get("env") or {})]
    assert token_steps == [ancestry_name]

    check = _step_named(job, check_name)
    assert check["id"] == "check"
    assert check["env"]["SHA"] == "${{ steps.resolve.outputs.sha }}"
    assert check["env"]["VERSION"] == "${{ steps.request.outputs.version }}"
    assert "GITHUB_TOKEN" not in check["env"], "the helper must not receive a GitHub token"
    check_script = check["run"]
    assert "python3 scripts/build_verifier_binary.py --check-release-version" in check_script
    assert "scripts/build_verifier_binary.py --print-release-assets" in check_script
    assert '"$GITHUB_OUTPUT"' in check_script

    # No step before the ancestry gate executes the verifier script or checks
    # out a tag ref; the ancestry check precedes the tag checkout and the helper.
    for step in job["steps"][:ancestry_index]:
        run = str(step.get("run") or "")
        assert "python3 scripts/verify_evidence_pack.py" not in run
        assert "scripts/farna-verifier.spec" not in run
    for step in job["steps"][:tag_checkout_index]:
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert "ref" not in (step.get("with") or {}), "no checkout before the ancestry gate may name a ref (the tag ref must wait for the gate)"
    ordered = "\n".join(str(step.get("run") or "") for step in job["steps"])
    assert ordered.index("git merge-base --is-ancestor") < ordered.index("python3 scripts/build_verifier_binary.py --check-release-version")

    build = workflow["jobs"]["build"]
    assert build["uses"] == "./.github/workflows/verifier-binaries.yml"
    # The build job receives the resolved SHA, never the mutable tag ref, and
    # needs the approval gate (approve is bound to verifier-release-approval).
    # The caller job cannot declare `environment`; the called build job declares
    # verifier-release.
    assert set(build["needs"]) == {"verify-version", "approve"}
    assert build["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert "refs/tags" not in build["with"]["ref"]
    assert "needs.verify-version.outputs.ref" not in str(build["with"]["ref"])
    assert "environment" not in build["with"]
    assert "environment" not in build

    release = workflow["jobs"]["release"]
    assert release["env"]["TAG"] == "verifier-v${{ needs.verify-version.outputs.version }}"
    assert release["env"]["VERSION"] == "${{ needs.verify-version.outputs.version }}"
    assert release["env"]["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"
    assert set(release["needs"]) == {"verify-version", "approve", "build"}
    assert release["environment"] == SIGNING_ENVIRONMENT
    release_checkout = next(step for step in release["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert release_checkout["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert "needs.verify-version.outputs.ref" not in str(release_checkout["with"]["ref"])


def test_the_resolve_step_reads_tool_version_from_the_tag_blob_without_executing_tag_code(tmp_path: Path) -> None:
    """TOOL_VERSION comes from `git show <sha>:scripts/verify_evidence_pack.py`; tag code never runs."""
    fixture = _make_release_fixture(tmp_path)
    resolve = _verify_version_step("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    output = tmp_path / "resolve-output.txt"
    marker = tmp_path / "tag-code-executed.marker"

    result = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v1.2.3",
            "VERSION": "1.2.3",
            "GITHUB_OUTPUT": output.as_posix(),
            "VERIFIER_TAG_EXECUTION_MARKER": marker.as_posix(),
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    written = output.read_text(encoding="utf-8")
    assert f"sha={fixture['main_sha']}" in written
    # The scripts/verify_evidence_pack.py in the tree would leave a marker if it
    # were ever executed; the step only reads the tag commit's blob with git show
    # and parses the constant as text.
    assert not marker.exists(), "the resolve step executed scripts/verify_evidence_pack.py; the tag script must only be read as a git blob and parsed as text"

    # The lightweight-tag fallback (no peeled ^{} line) resolves the same way.
    lightweight_output = tmp_path / "resolve-lightweight-output.txt"
    lightweight = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v2.0.0",
            "VERSION": "2.0.0",
            "GITHUB_OUTPUT": lightweight_output.as_posix(),
            "VERIFIER_TAG_EXECUTION_MARKER": marker.as_posix(),
        },
    )
    assert lightweight.returncode == 0, lightweight.stdout + lightweight.stderr
    assert f"sha={fixture['off_main_sha']}" in lightweight_output.read_text(encoding="utf-8")
    assert not marker.exists()


def test_the_resolve_step_fails_when_the_tag_does_not_exist(tmp_path: Path) -> None:
    fixture = _make_release_fixture(tmp_path)
    resolve = _verify_version_step("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    output = tmp_path / "missing-tag-output.txt"
    result = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={"TAG": "verifier-v9.9.9", "VERSION": "9.9.9", "GITHUB_OUTPUT": output.as_posix()},
    )
    assert result.returncode != 0, "a missing tag must fail the resolve step"
    combined = result.stdout + result.stderr
    assert "does not exist on origin" in combined
    assert "verifier-v9.9.9" in combined
    assert not output.exists()


def test_the_resolve_step_fails_when_the_tag_commit_tool_version_differs_from_the_requested_version(tmp_path: Path) -> None:
    fixture = _make_release_fixture(tmp_path)
    resolve = _verify_version_step("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    output = tmp_path / "mismatch-output.txt"
    result = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={"TAG": "verifier-v1.2.3", "VERSION": "1.3.0", "GITHUB_OUTPUT": output.as_posix()},
    )
    assert result.returncode != 0, "a tag whose TOOL_VERSION disagrees with the requested version must fail"
    combined = result.stdout + result.stderr
    assert "TOOL_VERSION 1.2.3" in combined
    assert "the requested version is 1.3.0" in combined
    assert not output.exists()


def test_the_ancestry_step_rejects_an_off_main_tag_commit_and_accepts_one_on_main(tmp_path: Path) -> None:
    fixture = _make_release_fixture(tmp_path)
    ancestry = _verify_version_step("Prove the tag commit is reachable from origin/main")

    off_main = _run_workflow_bash_step(
        tmp_path,
        ancestry["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v2.0.0",
            "SHA": fixture["off_main_sha"],
            "GITHUB_TOKEN": "test-token-not-a-real-secret",
        },
    )
    assert off_main.returncode != 0, "a tag commit that is not reachable from origin/main must fail closed"
    off_main_output = off_main.stdout + off_main.stderr
    assert "not reachable from origin/main" in off_main_output
    assert fixture["off_main_sha"] in off_main_output

    on_main = _run_workflow_bash_step(
        tmp_path,
        ancestry["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v1.2.3",
            "SHA": fixture["main_sha"],
            "GITHUB_TOKEN": "test-token-not-a-real-secret",
        },
    )
    assert on_main.returncode == 0, on_main.stdout + on_main.stderr
    assert "reachable from origin/main" in on_main.stdout


def test_the_release_fails_before_the_build_when_the_tag_has_no_committed_signing_key() -> None:
    """A verifier release MUST be signed: the committed public key is checked before the build starts."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    check = _step_named(job, "Assert TOOL_VERSION and require the committed signing key")
    script = check["run"]
    assert "if [ ! -s release/minisign.pub ]; then" in script
    assert "the tag has no committed release/minisign.pub; verifier releases require it" in script
    assert "exit 1" in script.split("if [ ! -s release/minisign.pub ]; then", 1)[1]
    # The build job depends on verify-version (and the approval gate), so this
    # check runs before anything is built.
    assert set(workflow["jobs"]["build"]["needs"]) == {"verify-version", "approve"}
    assert set(workflow["jobs"]["release"]["needs"]) == {"verify-version", "approve", "build"}


def test_the_release_workflow_derives_asset_names_from_the_script_and_attests_each_binary() -> None:
    """Asset names come from --print-release-assets; every binary is attested."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    release = workflow["jobs"]["release"]
    names = _step_names(release)

    resolve = _step_named(release, "Resolve and verify the expected release assets")
    assert resolve["id"] == "assets"
    resolve_script = resolve["run"]
    assert "mapfile -t expected < <(python3 scripts/build_verifier_binary.py --print-release-assets)" in resolve_script
    # The expected count is derived from the script's output, never a literal.
    assert "-ne 5" not in resolve_script
    assert 'if [ "${#expected[@]}" -eq 0 ]; then' in resolve_script
    assert 'paths="${paths}release-assets/${asset}"' in resolve_script
    assert 'echo "paths<<EOF"' in resolve_script

    sums = _step_named(release, "Write SHA256SUMS over the verifier binaries")
    assert "python3 ../scripts/build_verifier_binary.py --print-release-assets" in sums["run"]
    assert 'expected_count="$(python3 ../scripts/build_verifier_binary.py --print-release-assets | wc -l)"' in sums["run"]
    assert 'if [ "$(wc -l < SHA256SUMS)" -ne "$expected_count" ]; then' in sums["run"]
    assert "-ne 5" not in sums["run"]
    assert 'sha256sum "$asset" >> SHA256SUMS' in sums["run"]

    attest = _step_named(release, "Attest each verifier binary with build provenance")
    assert str(attest["uses"]).startswith(f"actions/attest-build-provenance@{ATTEST_ACTION_SHA}")
    assert attest["with"]["subject-path"] == "${{ steps.assets.outputs.paths }}"
    assert "attestations" in release["permissions"]
    assert "id-token" in release["permissions"]
    assert names.index("Resolve and verify the expected release assets") < names.index("Attest each verifier binary with build provenance")

    publish = _step_named(release, "Create or update the verifier GitHub release")
    publish_script = publish["run"]
    assert 'gh release view "${TAG}"' in publish_script
    assert 'gh release upload "${TAG}" "${assets[@]}" --clobber' in publish_script
    assert 'gh release create "${TAG}" "${assets[@]}"' in publish_script
    assert "--verify-tag" in publish_script
    assert "assets=(release-assets/SHA256SUMS release-assets/SHA256SUMS.minisig)" in publish_script
    assert 'assets+=("release-assets/minisign.pub")' in publish_script
    assert "python3 scripts/build_verifier_binary.py --print-release-assets" in publish_script


def test_the_verifier_release_is_never_marked_latest_on_create_or_existing_paths() -> None:
    """A verifier-v* release must never become /releases/latest (the bundle-v* install pointer)."""
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    publish = _step_named(release, "Create or update the verifier GitHub release")
    script = publish["run"]

    existing_open = 'if gh release view "${TAG}" >/dev/null 2>&1; then'
    assert existing_open in script
    existing_branch, new_branch = script[script.index(existing_open) :].split("\nelse\n", maxsplit=1)
    # Existing release: edit to Latest=false before re-uploading assets.
    assert 'gh release edit "${TAG}" --latest=false' in existing_branch
    assert existing_branch.index('gh release edit "${TAG}" --latest=false') < existing_branch.index("gh release upload")
    # New release: create with --latest=false.
    create_index = new_branch.index('gh release create "${TAG}"')
    create_command = new_branch[create_index : new_branch.index("\nfi")]
    assert "--latest=false" in create_command
    assert "--verify-tag" in create_command


def test_the_release_workflow_proves_the_published_assets_with_the_shipped_auditor_after_upload() -> None:
    """Post-upload, download the released assets and run verify_release_checksums.sh."""
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    names = _step_names(release)
    publish_index = names.index("Create or update the verifier GitHub release")
    audit_name = "Download the published assets and prove them with the shipped checksum script"
    audit_index = names.index(audit_name)
    assert publish_index < audit_index

    audit = _step_named(release, audit_name)
    script = audit["run"]
    assert 'gh release download "${TAG}" --dir "$audit_dir"' in script
    assert "cmp -s release/minisign.pub" in script
    assert "python3 scripts/build_verifier_binary.py --print-release-assets" in script
    assert 'bash scripts/verify_release_checksums.sh "$audit_dir"' in script

    # The shipped auditor proves the signature before trusting the checksum list.
    checksum_script = CHECKSUM_SCRIPT.read_text(encoding="utf-8")
    assert checksum_script.index("minisign -V ") < checksum_script.index("sha256sum --check")


def test_the_release_workflow_publishes_a_signed_checksum_list_and_the_committed_key() -> None:
    """The release signs SHA256SUMS and ships the committed minisign.pub as an asset."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    release = workflow["jobs"]["release"]
    names = _step_names(release)
    assert "Sign SHA256SUMS with minisign and verify the signature" in names
    sign_step = _step_named(release, "Sign SHA256SUMS with minisign and verify the signature")
    assert sign_step["env"]["SIGN_CHECKSUMS"] == "release-assets/SHA256SUMS"
    assert sign_step["env"]["MINISIGN_SECRET_KEY"] == "${{ secrets.MINISIGN_SECRET_KEY }}"

    require = _step_named(release, "Require the signed checksum list and committed key before publishing")
    assert "release-assets/SHA256SUMS.minisig" in require["run"]
    assert "release/minisign.pub" in require["run"]

    stage = _step_named(release, "Stage the committed public key for the release")
    assert "cp -- release/minisign.pub release-assets/minisign.pub" in stage["run"]
    # Unconditional: the key's presence was enforced before the build.
    assert "if [ -f release/minisign.pub ]" not in stage["run"]

    # The install block is inlined and the release carries the marked blocks.
    install = _step_named(release, "Install the pinned minisign the sign step needs")
    assert "# >>> far-3268 minisign install" in install["run"]
    assert "# >>> far-3268 sign and verify" in sign_step["run"]


def test_the_release_rechecks_the_remote_tag_sha_immediately_before_publish_and_before_proof() -> None:
    """A force-moved tag must fail immediately before publishing and again before the post-upload proof."""
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    assert release["env"]["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"
    rechecks = _release_recheck_steps()
    assert len(rechecks) == 2, f"expected two remote tag SHA rechecks, found {len(rechecks)}"

    publish_index = next(index for index, step in enumerate(release["steps"]) if step.get("name") == "Create or update the verifier GitHub release")
    audit_index = next(index for index, step in enumerate(release["steps"]) if step.get("name") == "Download the published assets and prove them with the shipped checksum script")
    recheck_indices = [index for index, _step in rechecks]
    assert recheck_indices == [publish_index - 1, audit_index - 1], "each tag-SHA recheck must sit immediately before its publish/proof step"
    for _index, step in rechecks:
        script = step["run"]
        assert 'git ls-remote origin "refs/tags/${TAG}^{}"' in script
        assert '"$peeled" != "${RELEASE_SHA}"' in script
        assert "exit 1" in script
        assert "refusing to" in script


def test_the_tag_sha_recheck_fails_when_the_remote_tag_moved_and_passes_on_the_verified_sha(tmp_path: Path) -> None:
    """Execute both recheck scripts: a moved tag fails closed, the verified SHA passes."""
    rechecks = _release_recheck_steps()
    assert len(rechecks) == 2
    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the tag-SHA rechecks")

    verified_sha = "a" * 40
    moved_sha = "b" * 40
    for index, step in rechecks:
        wrapper = tmp_path / f"recheck-{index}.sh"
        fake_git = "git() {\n  printf '%s\\trefs/tags/verifier-v1.2.3^{}\\n' \"${FAKE_SHA}\"\n}\n"
        wrapper.write_text(fake_git + step["run"], encoding="utf-8")
        env_base = {
            **os.environ,
            "TAG": "verifier-v1.2.3",
            "RELEASE_SHA": verified_sha,
        }
        moved = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
            [bash, wrapper.as_posix()],
            env={**env_base, "FAKE_SHA": moved_sha},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert moved.returncode != 0, "a remote tag moved off the verified commit must fail the check"
        moved_output = moved.stdout + moved.stderr
        assert "refusing to" in moved_output
        assert moved_sha in moved_output
        assert verified_sha in moved_output

        verified = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
            [bash, wrapper.as_posix()],
            env={**env_base, "FAKE_SHA": verified_sha},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert verified.returncode == 0, verified.stdout + verified.stderr


PYPI_TEST_VERSION = "1.2.3"
PYPI_WHEEL = f"farna_verifier-{PYPI_TEST_VERSION}-py3-none-any.whl"
PYPI_SDIST = f"farna_verifier-{PYPI_TEST_VERSION}.tar.gz"
PYPI_FOREIGN = f"farna_verifier-{PYPI_TEST_VERSION}-py3-none-macosx_11_0_arm64.whl"
PYPI_WHEEL_BYTES = b"verifier-wheel-bytes"
PYPI_SDIST_BYTES = b"verifier-sdist-bytes"


def _sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _write_state_stub(scripts_dir: Path, *, stdout: str, exit_code: int) -> None:
    """Write a stub pypi_publication_state.py that prints *stdout* and exits *exit_code*."""
    scripts_dir.mkdir(parents=True, exist_ok=True)
    body = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        # Write UTF-8 bytes so Windows does not translate \n to \r\n.
        f"sys.stdout.buffer.write({stdout.encode()!r})\n"
        f"raise SystemExit({exit_code})\n"
    )
    (scripts_dir / "pypi_publication_state.py").write_text(body, encoding="utf-8", newline="\n")


def _setup_pypi_workspace(
    tmp_path: Path,
    *,
    local_files: dict[str, bytes],
    helper_stdout: str,
    helper_exit: int,
) -> tuple[Path, Path]:
    """A temp packaging/farna-verifier dist plus the state-helper stubs.

    The pre-publish state step runs the helper from the workflow-commit
    checkout at ../../.workflow-tools/scripts/pypi_publication_state.py; the
    post-publish verification still runs the tag's shipped copy at
    ../../scripts/pypi_publication_state.py. Both stubs print the same result.
    """
    verifier_dir = tmp_path / "packaging" / "farna-verifier"
    dist = verifier_dir / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    for name, payload in local_files.items():
        (dist / name).write_bytes(payload)
    _write_state_stub(tmp_path / "scripts", stdout=helper_stdout, exit_code=helper_exit)
    _write_state_stub(tmp_path / ".workflow-tools" / "scripts", stdout=helper_stdout, exit_code=helper_exit)
    return verifier_dir, tmp_path / "github-output.txt"


@contextmanager
def _pypi_json_server(entries: list[dict[str, Any]]) -> Any:
    """Serve /pypi/farna-verifier/<version>/json locally so the workflow code hits a real HTTP URL."""
    payload = json.dumps({"info": {"version": PYPI_TEST_VERSION}, "urls": entries}).encode()
    expected_path = f"/pypi/farna-verifier/{PYPI_TEST_VERSION}/json"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == expected_path:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _json_entry(name: str, digest: str) -> dict[str, Any]:
    return {"filename": name, "digests": {"sha256": digest}}


def _run_single_line_workflow_step(
    tmp_path: Path,
    step_script: str,
    *,
    cwd: Path,
    output_path: Path,
    base_url: str,
) -> subprocess.CompletedProcess[str]:
    script = step_script.replace("https://pypi.org", base_url)
    output_path.write_text("", encoding="utf-8")
    return _run_workflow_bash_step(
        tmp_path,
        script,
        cwd=cwd,
        extra_env={
            "VERSION": PYPI_TEST_VERSION,
            "GITHUB_OUTPUT": output_path.as_posix(),
            "RUNNER_TEMP": tmp_path.as_posix(),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        },
    )


def _pypi_state_step() -> dict[str, Any]:
    return _step_named(_load_workflow(RELEASE_WORKFLOW)["jobs"]["publish-pypi"], "Check whether this version is already published on PyPI")


def _pypi_verify_step() -> dict[str, Any]:
    return _step_named(_load_workflow(RELEASE_WORKFLOW)["jobs"]["publish-pypi"], "Verify the PyPI publication against this build")


def test_the_release_workflow_publishes_the_verifier_wheel_to_pypi() -> None:
    """FAR-3448: a verifier release builds, checks, publishes and verifies the farna-verifier wheel."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["publish-pypi"]
    names = _step_names(job)

    assert set(job["needs"]) == {"verify-version", "release"}
    assert job["environment"] == PYPI_ENVIRONMENT
    # FAR-2744: the publish job timeout is raised to 90 minutes (product parity).
    assert job["timeout-minutes"] == 90
    assert job["env"]["VERSION"] == "${{ needs.verify-version.outputs.version }}"
    assert job["env"]["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"
    assert job["permissions"] == {"contents": "read"}
    assert job["concurrency"]["cancel-in-progress"] is False
    assert job["concurrency"]["group"] == "verifier-release-pypi-${{ needs.verify-version.outputs.version }}"
    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert "refs/tags" not in str(checkout["with"]["ref"])
    assert "outputs.ref" not in str(checkout["with"]["ref"])

    assert_commit = _step_named(job, "Assert the checkout is the verified commit and the version matches TOOL_VERSION")
    assert "git rev-parse HEAD" in assert_commit["run"]
    assert 'if [ "$head_sha" != "${RELEASE_SHA}" ]' in assert_commit["run"]
    assert "python3 scripts/build_verifier_binary.py --check-release-version" in assert_commit["run"]
    assert 'check-release-version "${VERSION}"' in assert_commit["run"]

    build = _step_named(job, "Build the farna-verifier distributions")
    assert build["working-directory"] == "packaging/farna-verifier"
    assert "uv build" in build["run"]
    assert "uvx --no-build --from twine==7.0.0 twine check dist/*" in build["run"]

    metadata = _step_named(job, "Assert the built wheel name and version match this release")
    assert metadata["working-directory"] == "packaging/farna-verifier"
    assert 'metadata["Name"] != "farna-verifier"' in metadata["run"]
    assert 'metadata["Version"] != version' in metadata["run"]
    assert 'os.environ["VERSION"]' in metadata["run"]

    state = _pypi_state_step()
    assert state["id"] == "pypi-state"
    state_script = state["run"]
    assert "scripts/pypi_publication_state.py" in state_script
    assert "--package farna-verifier" in state_script
    assert '--version "$VERSION"' in state_script
    assert 'case "$STATE_RC" in' in state_script
    assert "grep -qx 'ABSENT'" in state_script
    assert 'echo "publish=false" >> "$GITHUB_OUTPUT"' in state_script
    assert 'echo "publish=true" >> "$GITHUB_OUTPUT"' in state_script
    assert 'entry.get("digests")' in state_script
    assert "published digest mismatch" in state_script

    publish = _step_named(job, "Publish farna-verifier to PyPI")
    assert publish["if"] == "steps.pypi-state.outputs.publish == 'true'"
    assert str(publish["uses"]).startswith(f"pypa/gh-action-pypi-publish@{PYPI_PUBLISH_ACTION_SHA}")
    assert publish["with"] == {
        "packages-dir": "packaging/farna-verifier/dist",
        "attestations": False,
        "skip-existing": True,
        "password": "${{ secrets.PYPI_TOKEN }}",
    }

    verify = _pypi_verify_step()
    # The verification runs on EVERY state-check success path, including the
    # already-published skip path (publish=false).
    assert "if" not in verify
    assert verify["working-directory"] == "packaging/farna-verifier"
    verify_script = verify["run"]
    assert "scripts/pypi_publication_state.py" in verify_script
    assert "--package farna-verifier" in verify_script
    assert "MAX_POLLS=10" in verify_script
    assert "did not surface on PyPI with a matching file set and SHA-256 digests" in verify_script
    assert 'if [ "$LOCAL_FILES" = "$PUBLISHED_FILES" ]' in verify_script
    assert "https://pypi.org/pypi/farna-verifier/${VERSION}/json" in verify_script
    assert 'entry.get("digests")' in verify_script
    assert "published.get(name) != digest" in verify_script

    assert names.index("Build the farna-verifier distributions") < names.index("Check whether this version is already published on PyPI")
    assert names.index("Check whether this version is already published on PyPI") < names.index("Publish farna-verifier to PyPI")
    assert names.index("Publish farna-verifier to PyPI") < names.index("Verify the PyPI publication against this build")


# The helper exits 0 for every PUBLISHED shape (same set, strict subset, or a
# different set containing a foreign file), 1 for ABSENT (with its marker) and
# 2 for UNKNOWN. The workflow decision outputs are publish=false (same set,
# digests match), publish=true (strict subset, or absent) and a non-zero exit
# (foreign file, digest mismatch, absent without marker, unknown).
@pytest.mark.parametrize(
    ("scenario", "helper_exit", "helper_files", "json_entries", "expected_exit", "expected_publish"),
    [
        (
            "same_set",
            0,
            (PYPI_WHEEL, PYPI_SDIST),
            (_json_entry(PYPI_WHEEL, _sha256_hex(PYPI_WHEEL_BYTES)), _json_entry(PYPI_SDIST, _sha256_hex(PYPI_SDIST_BYTES))),
            0,
            False,
        ),
        (
            "strict_subset",
            0,
            (PYPI_WHEEL,),
            (_json_entry(PYPI_WHEEL, _sha256_hex(PYPI_WHEEL_BYTES)),),
            0,
            True,
        ),
        (
            "different_set_foreign_file",
            0,
            (PYPI_WHEEL, PYPI_FOREIGN),
            (_json_entry(PYPI_WHEEL, _sha256_hex(PYPI_WHEEL_BYTES)), _json_entry(PYPI_FOREIGN, _sha256_hex(b"foreign"))),
            1,
            None,
        ),
        (
            "different_set_digest_mismatch",
            0,
            (PYPI_WHEEL, PYPI_SDIST),
            (_json_entry(PYPI_WHEEL, _sha256_hex(PYPI_WHEEL_BYTES)), _json_entry(PYPI_SDIST, _sha256_hex(b"other-sdist"))),
            1,
            None,
        ),
        ("absent", 1, None, None, 0, True),
        ("unknown", 2, None, None, 1, None),
        ("absent_without_marker", 1, None, None, 1, None),
    ],
)
def test_the_pypi_state_decision_outputs_and_exit_codes_per_state(
    tmp_path: Path,
    scenario: str,
    helper_exit: int,
    helper_files: tuple[str, ...] | None,
    json_entries: tuple[dict[str, Any], ...] | None,
    expected_exit: int,
    expected_publish: bool | None,
) -> None:
    """Execute the workflow state-decision step for every state instead of grepping its message strings."""
    if scenario == "absent_without_marker":
        helper_stdout = ""
    elif helper_exit == 1:
        helper_stdout = "ABSENT\n"
    elif helper_exit == 2:
        helper_stdout = ""
    else:
        assert helper_files is not None
        helper_stdout = "".join(f"{name}\n" for name in sorted(helper_files))
    cwd, output_path = _setup_pypi_workspace(
        tmp_path,
        local_files={PYPI_WHEEL: PYPI_WHEEL_BYTES, PYPI_SDIST: PYPI_SDIST_BYTES},
        helper_stdout=helper_stdout,
        helper_exit=helper_exit,
    )
    entries = list(json_entries or [])
    with _pypi_json_server(entries) as base_url:
        result = _run_single_line_workflow_step(
            tmp_path,
            _pypi_state_step()["run"],
            cwd=cwd,
            output_path=output_path,
            base_url=base_url,
        )
    assert result.returncode == expected_exit, f"{scenario}: stdout={result.stdout}\nstderr={result.stderr}"
    written = output_path.read_text(encoding="utf-8")
    if expected_publish is None:
        assert "publish=" not in written, f"{scenario}: refusal must not write a publish decision"
    else:
        assert f"publish={'true' if expected_publish else 'false'}\n" in written


def test_the_pypi_verify_step_runs_on_the_skip_path_and_checks_digests(tmp_path: Path) -> None:
    """The verification step executes without an upload and fails on digest or foreign-file mismatch."""
    verify = _pypi_verify_step()
    assert "if" not in verify

    local_files = {PYPI_WHEEL: PYPI_WHEEL_BYTES, PYPI_SDIST: PYPI_SDIST_BYTES}
    helper_stdout = "".join(f"{name}\n" for name in sorted(local_files))
    cwd, output_path = _setup_pypi_workspace(
        tmp_path,
        local_files=local_files,
        helper_stdout=helper_stdout,
        helper_exit=0,
    )
    matching_entries = [
        _json_entry(PYPI_WHEEL, _sha256_hex(PYPI_WHEEL_BYTES)),
        _json_entry(PYPI_SDIST, _sha256_hex(PYPI_SDIST_BYTES)),
    ]
    with _pypi_json_server(matching_entries) as base_url:
        success = _run_single_line_workflow_step(
            tmp_path,
            verify["run"],
            cwd=cwd,
            output_path=output_path,
            base_url=base_url,
        )
    assert success.returncode == 0, success.stdout + success.stderr

    mismatched_entries = [
        _json_entry(PYPI_WHEEL, _sha256_hex(PYPI_WHEEL_BYTES)),
        _json_entry(PYPI_SDIST, _sha256_hex(b"different-sdist")),
    ]
    with _pypi_json_server(mismatched_entries) as base_url:
        mismatch = _run_single_line_workflow_step(
            tmp_path,
            verify["run"],
            cwd=cwd,
            output_path=output_path,
            base_url=base_url,
        )
    assert mismatch.returncode != 0, "a published digest mismatch must fail the verification"
    assert "digest mismatch" in mismatch.stdout + mismatch.stderr

    foreign_entries = [
        *matching_entries,
        _json_entry(PYPI_FOREIGN, _sha256_hex(b"foreign")),
    ]
    with _pypi_json_server(foreign_entries) as base_url:
        foreign = _run_single_line_workflow_step(
            tmp_path,
            verify["run"],
            cwd=cwd,
            output_path=output_path,
            base_url=base_url,
        )
    assert foreign.returncode != 0, "a foreign published file must fail the verification"


def test_the_verifier_signing_parameters_match_the_product_signing_workflows() -> None:
    """The azure/login and Azure/trusted-signing-action calls duplicate the product workflows exactly."""
    verifier_job = _workflow()["jobs"]["build-and-smoke"]
    verifier_login = _step_named(verifier_job, "Log in to Azure (OIDC)")
    verifier_sign = _step_named(verifier_job, "Sign the Windows binary with Azure Trusted Signing")
    for product_path in (SIGNING_CANARY_WORKFLOW, WINDOWS_INSTALLER_WORKFLOW):
        document = _load_workflow(product_path)
        steps = [step for job in document["jobs"].values() for step in (job.get("steps") or [])]
        logins = [step for step in steps if str(step.get("uses", "")).startswith("azure/login@")]
        signers = [step for step in steps if str(step.get("uses", "")).startswith("Azure/trusted-signing-action@")]
        # windows-installer.yml signs both the MXC executor assets and the
        # installer itself; every signing call must stay identical to the
        # verifier's pinned action parameters.
        expected_calls = 2 if product_path == WINDOWS_INSTALLER_WORKFLOW else 1
        assert len(logins) == expected_calls, f"{product_path.name} must carry {expected_calls} azure/login step(s)"
        assert len(signers) == expected_calls, f"{product_path.name} must carry {expected_calls} trusted-signing step(s)"
        for login in logins:
            assert verifier_login["uses"] == login["uses"]
            assert verifier_login["with"] == login["with"]
        for signer in signers:
            assert verifier_sign["uses"] == signer["uses"]
            # The only per-workflow difference is the folder of files to sign.
            verifier_params = {key: value for key, value in verifier_sign["with"].items() if key != "files-folder"}
            product_params = {key: value for key, value in signer["with"].items() if key != "files-folder"}
            assert verifier_params == product_params
    assert verifier_sign["with"]["files-folder"] == "dist/release"


def test_the_verifier_pypi_job_matches_the_product_pypi_publish_job() -> None:
    """The duplicated verifier PyPI job stays tied to release-unified.yml's action pin, twine version and helper."""
    verifier_job = _load_workflow(RELEASE_WORKFLOW)["jobs"]["publish-pypi"]
    product_job = _product_workflow("release-unified.yml")["jobs"]["publish-pypi"]

    verifier_publish = _step_named(verifier_job, "Publish farna-verifier to PyPI")
    product_publish = next(step for step in product_job["steps"] if str(step.get("uses", "")).startswith("pypa/gh-action-pypi-publish@"))
    assert verifier_publish["uses"] == product_publish["uses"]
    assert verifier_publish["uses"].startswith(f"pypa/gh-action-pypi-publish@{PYPI_PUBLISH_ACTION_SHA}")
    assert verifier_publish["with"]["attestations"] == product_publish["with"]["attestations"]
    assert verifier_publish["with"]["password"] == product_publish["with"]["password"]
    assert verifier_publish["with"]["skip-existing"] is True
    assert "skip-existing" not in product_publish["with"]

    verifier_build = _step_named(verifier_job, "Build the farna-verifier distributions")
    product_build = next(step for step in product_job["steps"] if step.get("name") == "Build the Python distributions")

    def twine_pin(script: str) -> str:
        match = re.search(r"twine==([0-9A-Za-z.]+)", script)
        assert match is not None, f"no pinned twine version in: {script}"
        return match.group(1)

    assert twine_pin(verifier_build["run"]) == "7.0.0"
    assert twine_pin(product_build["run"]) == "7.0.0"

    verifier_state = _pypi_state_step()
    product_state = next(step for step in product_job["steps"] if step.get("name") == "Check whether this version is already published on PyPI")
    # FAR-3548: the verifier release runs the helper from the workflow-commit
    # checkout, never from the verified tag's scripts.
    assert "../../.workflow-tools/scripts/pypi_publication_state.py" in verifier_state["run"]
    assert "../../scripts/pypi_publication_state.py" not in verifier_state["run"]
    assert "../scripts/pypi_publication_state.py" in product_state["run"]
    for script in (verifier_state["run"], product_state["run"]):
        assert "--attempts 6" in script
        assert "--delay-seconds 10" in script

    verifier_verify = _pypi_verify_step()
    product_verify = next(step for step in product_job["steps"] if step.get("name") == "Verify the PyPI publication after upload")
    for script in (verifier_verify["run"], product_verify["run"]):
        assert "scripts/pypi_publication_state.py" in script
        assert "--attempts 1" in script
        assert "--delay-seconds 0" in script


def test_the_docs_state_the_operator_requirements_and_the_dispatch_from_main_model() -> None:
    """The docs must state the main-branch dispatch model and the operator requirements accurately."""
    docs = (REPO_ROOT / "docs" / "offline-verifiable-evidence.md").read_text(encoding="utf-8")
    flat = " ".join(docs.split())

    # The old tag-ref model claims must be gone: the ref-name restriction is not
    # the control, and the release is not tag-only.
    assert "live in the protected GitHub Environment" not in flat
    assert "restricted to `verifier-v*` tag refs" not in flat
    assert "The verifier release is tag-only" not in flat
    assert "no version input" not in flat
    assert "dispatch from a branch is refused" not in flat
    assert "the build-provenance attestation's commit SHA is the tag commit" not in flat
    # The old environment-secret claims and invented secret names must be gone.
    assert "seven Windows and macOS platform signing credentials there as environment secrets" not in flat
    assert "a same-repo pull request (whose ref is not `main`) cannot reach its secrets" not in flat
    assert "`MINISIGN_SECRET_KEY` remains repository-scoped today" not in flat
    for name in _invented_secret_names():
        assert name not in flat, f"the docs must not name the invented signing secret {name}"

    # Dispatch-from-main model and how to run it.
    assert "has no `push` trigger and accepts only a `workflow_dispatch` from `main`" in flat
    assert 'select the `main` branch in the "Use workflow from" picker' in flat
    assert "supply the required `version` input" in flat
    assert "any other dispatch ref fails closed" in flat
    assert "reads `TOOL_VERSION` from that tag commit's `scripts/verify_evidence_pack.py` with `git show`" in flat
    assert "without executing anything from the tag" in flat
    assert "an ancestor of `origin/main`" in flat
    assert "The build and release jobs receive that verified SHA, never the mutable tag" in flat

    # Attestation honesty: the run's main commit vs the verified tag SHA built.
    assert "The attestation names the run's main commit, not the tag commit" in flat
    assert "the binaries are built from the verified tag SHA" in flat
    assert "the dispatched default-branch commit that ran the reviewed workflow definition" in flat

    # Approval gate + environment-scoped signing credentials (FAR-3432).
    # The docs enumerate the nine signing secret names as environment secrets.
    assert "The verifier release is gated by a lightweight `approve` job bound to the GitHub Environment `verifier-release-approval`" in flat
    assert "restricted to the `main` branch, with required reviewers `farnalabs` and `farna-reviewbot` and self-review prevented" in flat
    assert "That environment is the single approval gate and carries no secrets" in flat
    assert "The signing credentials are environment-scoped, not repository secrets" in flat
    assert "The `verifier-release` environment holds the same nine signing secrets the product release workflows use" in flat
    assert "It is restricted to the `main` branch with no required reviewers" in flat
    assert "The repository-level copies of the signing secrets are deleted" in flat
    assert "A same-repo pull request workflow that edits a workflow file cannot read an environment secret" in flat
    assert "The verifier signing jobs bind `verifier-release`" in flat
    assert "`repo:farnalabs@295734645/farna-control@1355129421:environment:verifier-release`" in flat
    assert "`PYPI_TOKEN` publishes the wheel from the `pypi` environment" in flat
    assert "The publish job declares it and pauses for approval" in flat
    assert "[release-process.md](release-process.md)" in docs
    assert "[release artefact verification ladder](#release-artefact-verification-ladder)" in docs
    for name in EXPECTED_CALL_SECRETS:
        assert name in flat, f"the docs must name the environment-scoped signing secret {name}"
    assert "MINISIGN_SECRET_KEY" in flat

    # PyPI wheel publication.
    assert "A verifier release also publishes the standalone `farna-verifier` wheel to PyPI" in flat
    assert "packaging/farna-verifier" in flat
    assert "checked with `twine check`" in flat
    assert "strict subset from a partial upload resumes with `skip-existing`" in flat
    assert "foreign file or digest mismatch is refused" in flat
    assert "published file set and SHA-256 digests" in flat
    assert "`pypi` environment" in flat

    # The tag ruleset is the closure for a force-move; the rechecks are detection.
    assert "repository tag ruleset" in flat
    assert "blocking force-push and deletion of `refs/tags/verifier-v*`" in flat
    assert "closure for a force-moved tag" in flat
    assert "are detection of a move, not prevention" in flat
