#!/usr/bin/env python3
"""Release preflight discovery gate for Farna Control unified release workflow (FAR-2344).

Evaluates all release preconditions independently in a single pass without failing
early, so that every check is exercised and a comprehensive failure matrix is
rendered in one run.

Checks included:
  1. Schema freshness: verify schema freshness gate status or check schema drift.
  2. macOS installer inputs: check workflow inputs contract (semver, mode).
  3. Inno Setup availability on Windows, required only when Windows is included.
  4. GHCR auth / buildx context / tag availability.
  5. rc_tag output defined and propagated.
  6. uv.lock freshness for release version bump.
  7. Release-freeze marker state valid and movable (FAR-2317 tag ruleset).
  8. Windows native artifacts payload present, required only when Windows is included.
  9. Release secret presence check (always required for cut/recut/promote) plus the
     Azure Trusted Signing secrets, required only when Windows is included
     (values never printed!).
 10. Helm chart artefact validation (files always required; ``helm lint`` only when
     a local ``helm`` binary is available, otherwise deferred to CI).
 11. Branch merge-conflict check against main.
 12. Signing canary precondition: the latest ``signing-canary.yml`` run on main
     must be successful before a real signed release; ``dry-run`` is exempt
     (contract-only rehearsal, publishes nothing).

Windows native packaging is Beta scope: every Windows-only check is skipped with an
explicit result unless ``include_windows`` is enabled (``--include-windows`` /
``INCLUDE_WINDOWS=true``; the longer ``RELEASE_INCLUDE_WINDOWS`` is still honoured as
a fallback so existing callers keep working).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_GITHUB_DIR = ".github"
_WINDOWS_ARTIFACTS_ZIP = "windows-native-artifacts.zip"
_WINDOWS_ARTIFACTS_WORKFLOW = "windows-artifacts.yml"
_WINDOWS_ARTIFACTS_ARTIFACT = "windows-native-artifacts"
_WINDOWS_PAYLOAD_SHA256_ENV = "WINDOWS_PAYLOAD_SHA256"
_WINDOWS_ARTIFACT_DOWNLOAD_TIMEOUT_SECONDS = 300
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_INNO_PINS_PATH = "scripts/bundle-versions-windows.env"
_PINNED_INNO_SETUP_RE = re.compile(
    r"\bInstall-PinnedInnoSetup\b[^\r\n]*\s-PinsPath\s+['\"]?" + re.escape(_INNO_PINS_PATH) + r"['\"]?(?:\s|$)",
    re.IGNORECASE,
)
_REQUIRE_ISCC_RE = re.compile(
    r"\btest-windows-installer\.ps1\b[^\r\n]*\s-RequireIscc\b(?!\s*:\s*\$?false)",
    re.IGNORECASE,
)


def _consume_single_quoted(line: str, index: int, chars: list[str]) -> int:
    length = len(line)
    chars.append(line[index])
    index += 1
    while index < length:
        char = line[index]
        chars.append(char)
        if char == "'":
            if index + 1 < length and line[index + 1] == "'":
                chars.append(line[index + 1])
                index += 2
                continue
            return index + 1
        index += 1
    return index


def _consume_double_quoted(line: str, index: int, chars: list[str]) -> int:
    length = len(line)
    chars.append(line[index])
    index += 1
    while index < length:
        char = line[index]
        chars.append(char)
        if char == "`" and index + 1 < length:
            chars.append(line[index + 1])
            index += 2
            continue
        if char == '"':
            if index + 1 < length and line[index + 1] == '"':
                chars.append(line[index + 1])
                index += 2
                continue
            return index + 1
        index += 1
    return index


def _strip_inline_comment(line: str) -> str:
    chars: list[str] = []
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if char == "'":
            index = _consume_single_quoted(line, index, chars)
        elif char == '"':
            index = _consume_double_quoted(line, index, chars)
        elif char == "`" and index + 1 < length:
            chars.append(line[index : index + 2])
            index += 2
        elif char == "#":
            break
        else:
            chars.append(char)
            index += 1
    return "".join(chars)


def _strip_powershell_comments(content: str) -> str:
    def _blank_block(match: re.Match[str]) -> str:
        return "".join("\n" if ch == "\n" else " " for ch in match.group(0))

    without_blocks = re.sub(r"<#.*?#>", _blank_block, content, flags=re.DOTALL)
    return "\n".join(_strip_inline_comment(line) for line in without_blocks.splitlines())


def _normalise_sha256(value: str) -> str:
    """Return a bare lowercase SHA-256 hex digest from ``<hex>`` or ``sha256:<hex>``."""
    digest = value.strip().lower()
    return digest.removeprefix("sha256:")


@dataclass
class PreflightCheckResult:
    """Outcome of a single preflight check."""

    name: str
    passed: bool
    details: str


def default_run_cmd(
    cmd: list[str],
    cwd: Path | str | None = None,
    timeout: int = 60,
    env: dict[str, str] | None = None,
    stdin_data: str | None = None,
) -> tuple[int, str, str]:
    """Execute a subprocess command returning (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
            input=stdin_data,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", f"Command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return 1, "", f"OS error running command {cmd}: {exc}"


def default_download_artifact(
    gh_repo: str,
    artifact_id: str,
    dest: Path,
    cwd: Path | str | None = None,
    timeout: int = _WINDOWS_ARTIFACT_DOWNLOAD_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Download an Actions artifact archive to *dest* with ``gh api``.

    The Actions artifacts endpoint streams the wrapper zip archive uploaded by
    ``actions/upload-artifact``. Its bytes are written straight to *dest* (never
    decoded as text) and the download is bounded by *timeout*, so the caller can
    hash the inner payload zip it contains.
    """
    cmd = ["gh", "api", f"repos/{gh_repo}/actions/artifacts/{artifact_id}/zip"]
    try:
        with dest.open("wb") as handle:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                stdout=handle,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                env=env,
            )
    except FileNotFoundError:
        return 127, "", f"Command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return 1, "", f"OS error running command {cmd}: {exc}"
    if proc.returncode != 0:
        stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
        return proc.returncode, "", stderr_text or f"exit code {proc.returncode}"
    return 0, "", ""


class ReleasePreflightChecker:
    """Evaluates all release preconditions and formats summary reports."""

    def __init__(
        self,
        mode: str = "dry-run",
        version: str = "",
        freeze: bool = False,
        include_windows: bool = False,
        repo_root: Path | str | None = None,
        env: dict[str, str] | None = None,
        run_cmd: Callable[..., tuple[int, str, str]] | None = None,
        download_artifact: Callable[..., tuple[int, str, str]] | None = None,
    ) -> None:
        self.mode = mode.strip()
        self.version = version.strip()
        self.freeze = freeze
        self.include_windows = include_windows
        self.env = env if env is not None else dict(os.environ)
        self.run_cmd = run_cmd if run_cmd is not None else default_run_cmd
        self.download_artifact = download_artifact if download_artifact is not None else default_download_artifact

        if repo_root is not None:
            self.repo_root = Path(repo_root).resolve()
        else:
            self.repo_root = Path(__file__).resolve().parent.parent

    # -------------------------------------------------------------------------
    # 1. Schema freshness
    # -------------------------------------------------------------------------
    def check_schema_freshness(self) -> PreflightCheckResult:
        name = "Schema freshness"
        schema_file = self.repo_root / "frontend" / "src" / "lib" / "api" / "schema.ts"
        file_result, size = self._validate_schema_file(schema_file, name)
        if file_result is not None:
            return file_result

        # In CI (or whenever a GitHub token and repository are supplied), prove
        # the schema-freshness gate actually ran and passed on the target
        # commit. A file existing is not evidence that the generated schema
        # matches the backend.
        ci_result = self._ci_schema_freshness_gate(name)
        if ci_result is not None:
            return ci_result

        return PreflightCheckResult(
            name,
            True,
            f"frontend/src/lib/api/schema.ts present and valid ({size} bytes)",
        )

    @staticmethod
    def _validate_schema_file(schema_file: Path, name: str) -> tuple[PreflightCheckResult | None, int]:
        """Return a failure result for an unusable schema file, else ``(None, size)``."""
        if not schema_file.exists():
            return PreflightCheckResult(name, False, "frontend/src/lib/api/schema.ts does not exist"), 0
        try:
            size = schema_file.stat().st_size
        except OSError as exc:
            return PreflightCheckResult(name, False, f"Could not inspect schema.ts: {exc}"), 0
        if size == 0:
            return PreflightCheckResult(name, False, "frontend/src/lib/api/schema.ts is empty (0 bytes)"), 0
        return None, size

    def _ci_schema_freshness_gate(self, name: str) -> PreflightCheckResult | None:
        """Prove the schema-freshness CI gate ran green, when CI context is present."""
        gh_token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")
        gh_repo = self.env.get("GITHUB_REPOSITORY")
        if not (gh_token and gh_repo):
            return None

        target_sha = self._resolve_target_sha()
        if not target_sha:
            return None

        gate = self._lookup_schema_freshness_gate(target_sha, gh_repo)
        if gate is not None:
            return gate
        if self.mode in ("cut", "recut"):
            return PreflightCheckResult(
                name,
                True,
                f"No CI run found yet for commit {target_sha[:7]} in repository {gh_repo}; downstream schema-freshness step will wait for CI",
            )
        return None

    def _resolve_target_sha(self) -> str:
        target_sha = self.env.get("CUT_SHA") or self.env.get("GITHUB_SHA") or ""
        if target_sha:
            return target_sha
        rc, stdout, _ = self.run_cmd(["git", "rev-parse", "HEAD"], cwd=self.repo_root)
        return stdout.strip() if rc == 0 and stdout.strip() else ""

    def _lookup_schema_freshness_gate(self, target_sha: str, gh_repo: str) -> PreflightCheckResult | None:
        """Return the schema-freshness verdict for *target_sha*, or ``None``.

        ``None`` means "no CI run found", which the caller decides on by mode.
        A failed query is a hard failure, never evidence of absence.
        """
        name = "Schema freshness"
        rc, stdout, stderr = self.run_cmd(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                "ci.yml",
                "--commit",
                target_sha,
                "--limit",
                "10",
                "--json",
                "databaseId",
            ],
            cwd=self.repo_root,
            env=self.env,
        )
        if rc != 0:
            reason = (stderr or stdout).strip() or f"exit code {rc}"
            return PreflightCheckResult(
                name,
                False,
                f"Could not query CI runs for commit {target_sha[:7]}: {reason}",
            )

        try:
            runs = json.loads(stdout) if stdout.strip() else []
        except json.JSONDecodeError:
            return PreflightCheckResult(
                name,
                False,
                f"Could not parse the CI run list for commit {target_sha[:7]}",
            )
        if not runs:
            return None
        return self._first_green_schema_verdict(runs, gh_repo, target_sha, name)

    def _first_green_schema_verdict(self, runs: list[object], gh_repo: str, target_sha: str, name: str) -> PreflightCheckResult:
        """Scan every CI run for a green schema-freshness verdict.

        A commit can have more than one CI run (re-runs, docs-only pushes),
        and the Schema freshness job may be absent from some of them. Check
        every run until one proves the gate green; a run without the job is
        not evidence either way, so keep looking. The first non-green verdict
        is returned only when no run proved green.
        """
        non_green: PreflightCheckResult | None = None
        for run in runs:
            if not isinstance(run, dict):
                continue
            run_id = str(run.get("databaseId", "") or "")
            if not run_id:
                continue
            verdict = self._schema_freshness_job_verdict(run_id, gh_repo, target_sha, name)
            if verdict is None:
                continue
            if verdict.passed:
                return verdict
            non_green = non_green or verdict

        if non_green is not None:
            return non_green
        return PreflightCheckResult(
            name,
            False,
            f"Schema freshness job not found in any CI run on commit {target_sha[:7]}",
        )

    def _schema_freshness_job_verdict(self, run_id: str, gh_repo: str, target_sha: str, name: str) -> PreflightCheckResult | None:
        """Return the schema-freshness verdict for one run, or ``None`` if absent."""
        rc_jobs, stdout_jobs, stderr_jobs = self.run_cmd(
            [
                "gh",
                "api",
                f"repos/{gh_repo}/actions/runs/{run_id}/jobs",
                "--jq",
                '[.jobs[] | select(.name == "Schema freshness")][0] // empty',
            ],
            cwd=self.repo_root,
            env=self.env,
        )
        if rc_jobs != 0:
            reason = (stderr_jobs or stdout_jobs).strip() or f"exit code {rc_jobs}"
            return PreflightCheckResult(
                name,
                False,
                f"Could not read the jobs of CI run {run_id}: {reason}",
            )

        if not stdout_jobs.strip():
            return None

        try:
            job_data = json.loads(stdout_jobs)
        except json.JSONDecodeError:
            return PreflightCheckResult(
                name,
                False,
                f"Could not parse the schema-freshness job of CI run {run_id}",
            )

        conclusion = job_data.get("conclusion")
        status = str(job_data.get("status") or "").lower()
        if conclusion == "success":
            return PreflightCheckResult(
                name,
                True,
                f"Schema freshness gate passed on commit {target_sha[:7]} (run {run_id})",
            )
        if conclusion == "failure":
            return PreflightCheckResult(
                name,
                False,
                f"Schema freshness gate failed on commit {target_sha[:7]} (run {run_id})",
            )
        if status in ("in_progress", "queued", "waiting") and conclusion != "failure":
            return PreflightCheckResult(
                name,
                True,
                f"Schema freshness gate is in progress on commit {target_sha[:7]} (run {run_id}, status: {status}); downstream schema-freshness step will wait for completion",
            )
        return PreflightCheckResult(
            name,
            False,
            f"Schema freshness gate not green on commit {target_sha[:7]} (status: {status}, conclusion: {conclusion})",
        )

    # -------------------------------------------------------------------------
    # 2. macOS installer inputs
    # -------------------------------------------------------------------------
    def check_macos_installer_inputs(self) -> PreflightCheckResult:
        name = "macOS installer inputs"
        valid_modes = {"cut", "recut", "promote", "dry-run"}
        if self.mode not in valid_modes:
            return PreflightCheckResult(
                name,
                False,
                f"Invalid release mode '{self.mode}'; must be one of {sorted(valid_modes)}",
            )

        if not self.version:
            return PreflightCheckResult(
                name,
                False,
                "Release version is empty; required in semver X.Y.Z form (e.g. 0.1.0)",
            )

        if not re.match(r"^\d+\.\d+\.\d+$", self.version):
            return PreflightCheckResult(
                name,
                False,
                f"Release version '{self.version}' is invalid; must be semver X.Y.Z (e.g. 0.1.0)",
            )

        macos_workflow = self.repo_root / _GITHUB_DIR / "workflows" / "macos-installer.yml"
        if not macos_workflow.exists():
            return PreflightCheckResult(
                name,
                False,
                ".github/workflows/macos-installer.yml is missing from repository",
            )

        return PreflightCheckResult(
            name,
            True,
            f"Inputs contract valid: mode='{self.mode}', version='{self.version}' (semver X.Y.Z)",
        )

    # -------------------------------------------------------------------------
    # 3. Inno Setup availability on Windows
    # -------------------------------------------------------------------------
    def check_inno_setup_availability(self) -> PreflightCheckResult:
        name = "Inno Setup availability on Windows"
        if not self.include_windows:
            return PreflightCheckResult(
                name,
                True,
                "Skipped: the Windows native installer is Beta scope and include_windows=false, so no Inno Setup inputs are required",
            )
        iss_path = self.repo_root / "deploy" / "windows" / "modulo.iss"
        if not iss_path.exists():
            return PreflightCheckResult(name, False, "deploy/windows/modulo.iss is missing")

        try:
            iss_text = iss_path.read_text(encoding="utf-8")
        except OSError as exc:
            return PreflightCheckResult(name, False, f"Could not read deploy/windows/modulo.iss: {exc}")

        # Check for preprocessor violation: leading '#' followed by digit (character code literal)
        violation = self._iss_preprocessor_violation(iss_text)
        if violation is not None:
            line_num, stripped = violation
            return PreflightCheckResult(
                name,
                False,
                f"deploy/windows/modulo.iss line {line_num} starts with invalid character-code literal: '{stripped}'",
            )

        if "[Setup]" not in iss_text:
            return PreflightCheckResult(
                name,
                False,
                "deploy/windows/modulo.iss missing required [Setup] section",
            )

        win_workflow = self.repo_root / _GITHUB_DIR / "workflows" / "windows-installer.yml"
        if not win_workflow.exists():
            return PreflightCheckResult(
                name,
                False,
                ".github/workflows/windows-installer.yml is missing",
            )

        try:
            workflow_content = win_workflow.read_text(encoding="utf-8")
        except OSError as exc:
            return PreflightCheckResult(name, False, f"Could not read windows-installer.yml: {exc}")
        cleaned_workflow = _strip_powershell_comments(workflow_content)
        active_lines = [stripped for line in cleaned_workflow.splitlines() if (stripped := line.strip())]
        if not any(_PINNED_INNO_SETUP_RE.search(line) for line in active_lines):
            return PreflightCheckResult(
                name,
                False,
                "windows-installer.yml does not install pinned Inno Setup (Install-PinnedInnoSetup -PinsPath scripts/bundle-versions-windows.env)",
            )
        if not any(_REQUIRE_ISCC_RE.search(line) for line in active_lines):
            return PreflightCheckResult(
                name,
                False,
                "windows-installer.yml does not require the Inno Setup compile proof (-RequireIscc)",
            )

        launcher_helper = self.repo_root / "scripts" / "create-windows-launcher.ps1"
        if not launcher_helper.exists():
            return PreflightCheckResult(
                name,
                False,
                "scripts/create-windows-launcher.ps1 is missing",
            )

        return PreflightCheckResult(
            name,
            True,
            f"Inno Setup workflow proof (pinned install and -RequireIscc compile gate), modulo.iss preprocessor syntax, and launcher script verified{self._local_iscc_note()}",
        )

    @staticmethod
    def _iss_preprocessor_violation(iss_text: str) -> tuple[int, str] | None:
        """Return the first character-code literal line in *iss_text*, if any."""
        for line_num, line in enumerate(iss_text.splitlines(), start=1):
            stripped = line.strip()
            if re.match(r"^#\d+", stripped):
                return line_num, stripped
        return None

    def _local_iscc_note(self) -> str:
        """Return a diagnostic note about a locally installed Inno Setup compiler."""
        if sys.platform != "win32":
            return ""
        iscc_found = shutil.which("ISCC.exe")
        if not iscc_found:
            for env_var in ("ProgramFiles", "ProgramFiles(x86)"):
                pf = self.env.get(env_var)
                if not pf:
                    continue
                candidate = Path(pf) / "Inno Setup 6" / "ISCC.exe"
                if candidate.exists():
                    iscc_found = str(candidate)
                    break
        return f" (local compiler found at {iscc_found})" if iscc_found else ""

    # -------------------------------------------------------------------------
    # 4. GHCR auth / buildx context / tag availability
    # -------------------------------------------------------------------------
    def check_ghcr_and_buildx(self) -> PreflightCheckResult:
        name = "GHCR auth / buildx context / tag availability"
        is_ci = self.env.get("GITHUB_ACTIONS") == "true"
        gh_token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")

        if is_ci and not gh_token:
            return PreflightCheckResult(
                name,
                False,
                "GH_TOKEN / GITHUB_TOKEN is missing in environment for GHCR authentication",
            )

        missing_dockerfiles = self._missing_dockerfiles()
        if missing_dockerfiles:
            return PreflightCheckResult(
                name,
                False,
                f"Missing release Dockerfile(s): {', '.join(missing_dockerfiles)}",
            )

        buildx_note = ""
        if is_ci and gh_token:
            buildx_result, buildx_note = self._verify_buildx_and_login(gh_token, name)
            if buildx_result is not None:
                return buildx_result

        tag_result = self._check_release_tags(name)
        if tag_result is not None:
            return tag_result

        return PreflightCheckResult(
            name,
            True,
            f"GHCR token configured, 4 container build contexts verified, and release tags available.{buildx_note}",
        )

    def _missing_dockerfiles(self) -> list[str]:
        dockerfiles = [
            ("all-in-one", self.repo_root / "deploy" / "docker" / "Dockerfile.all-in-one"),
            ("backend", self.repo_root / "backend" / "Dockerfile"),
            ("frontend", self.repo_root / "frontend" / "Dockerfile.prod"),
            ("runner-opencode", self.repo_root / "deploy" / "docker" / "runner-opencode.Dockerfile"),
        ]
        return [img for img, path in dockerfiles if not path.exists()]

    def _verify_buildx_and_login(self, gh_token: str, name: str) -> tuple[PreflightCheckResult | None, str]:
        """Prove buildx works and the GHCR credential authenticates.

        Returns ``(failure_result_or_None, buildx_note)``.
        """
        # The runner must have a docker CLI with a working buildx builder,
        # because every publish path builds with `docker buildx build`.
        rc, stdout, stderr = self.run_cmd(["docker", "buildx", "version"], cwd=self.repo_root)
        if rc != 0:
            reason = (stderr or stdout).strip() or f"exit code {rc}"
            return PreflightCheckResult(
                name,
                False,
                f"docker buildx is unavailable on the runner: {reason}",
            ), ""
        buildx_note = f" buildx: {stdout.strip().splitlines()[0]}." if stdout.strip() else ""

        # Prove the GHCR credential actually authenticates rather than
        # assuming the token carries registry access. The token is fed on
        # stdin and never printed.
        registry_user = self.env.get("REGISTRY_USER") or self.env.get("GITHUB_ACTOR") or "github-actions"
        rc_login, _, stderr_login = self.run_cmd(
            ["docker", "login", "ghcr.io", "-u", registry_user, "--password-stdin"],
            cwd=self.repo_root,
            stdin_data=gh_token,
        )
        if rc_login != 0:
            reason = stderr_login.strip().splitlines()[-1] if stderr_login.strip() else f"exit code {rc_login}"
            return PreflightCheckResult(
                name,
                False,
                f"GHCR authentication failed for user '{registry_user}': {reason}",
            ), buildx_note
        return None, buildx_note

    def _check_release_tags(self, name: str) -> PreflightCheckResult | None:
        """Reject a duplicate cut when vX.Y.Z / bundle-vX.Y.Z already exist."""
        if self.mode != "cut" or not self.version:
            return None

        target_tags = [f"v{self.version}", f"bundle-v{self.version}"]
        rc, stdout, _ = self.run_cmd(["git", "tag", "-l", *target_tags], cwd=self.repo_root)
        if rc == 0 and stdout.strip():
            existing = [t.strip() for t in stdout.splitlines() if t.strip() in target_tags]
            if existing:
                return PreflightCheckResult(
                    name,
                    False,
                    f"Release tag(s) already exist locally: {', '.join(existing)}; duplicate cut refused",
                )

        for tag in target_tags:
            rc_remote, _, _ = self.run_cmd(
                ["git", "ls-remote", "--exit-code", "origin", f"refs/tags/{tag}"],
                cwd=self.repo_root,
            )
            if rc_remote == 0:
                return PreflightCheckResult(
                    name,
                    False,
                    f"Release tag '{tag}' already exists on origin; duplicate cut refused",
                )
        return None

    # -------------------------------------------------------------------------
    # 5. rc_tag output defined and propagated
    # -------------------------------------------------------------------------
    def check_rc_tag_propagation(self) -> PreflightCheckResult:
        name = "rc_tag output defined and propagated"
        workflow_file = self.repo_root / _GITHUB_DIR / "workflows" / "release-unified.yml"
        if not workflow_file.exists():
            return PreflightCheckResult(name, False, ".github/workflows/release-unified.yml is missing")

        try:
            content = workflow_file.read_text(encoding="utf-8")
        except OSError as exc:
            return PreflightCheckResult(name, False, f"Could not read release-unified.yml: {exc}")

        for required, message in (
            (
                "rc_tag: ${{ steps.rc-output.outputs.rc_tag }}",
                "release-unified.yml: 'release' job does not declare 'rc_tag: ${{ steps.rc-output.outputs.rc_tag }}'",
            ),
            ("id: rc-output", "release-unified.yml: 'rc-output' step missing in 'release' job"),
            (
                "rc_tag: ${{ needs.release.outputs.rc_tag }}",
                "release-unified.yml: dependent jobs do not reference '${{ needs.release.outputs.rc_tag }}'",
            ),
        ):
            if required not in content:
                return PreflightCheckResult(name, False, message)

        expected_tag, failure = self._resolve_expected_rc_tag(name)
        if failure is not None:
            return failure

        return PreflightCheckResult(
            name,
            True,
            f"Workflow rc_tag outputs declared and expected tag resolved to '{expected_tag}'",
        )

    def _resolve_expected_rc_tag(self, name: str) -> tuple[str, PreflightCheckResult | None]:
        """Resolve the expected rc_tag for this mode, or a failure result."""
        if self.mode == "dry-run":
            return f"v{self.version}-dry-run", None

        if self.mode in ("cut", "recut"):
            # Determine next free RC number
            rc, stdout, _ = self.run_cmd(
                ["git", "tag", "-l", f"v{self.version}-rc*"],
                cwd=self.repo_root,
            )
            local_tags = set(stdout.splitlines()) if rc == 0 else set()
            n = 1
            while f"v{self.version}-rc{n}" in local_tags:
                n += 1
            return f"v{self.version}-rc{n}", None

        if self.mode == "promote":
            rc, stdout, _ = self.run_cmd(
                ["git", "tag", "-l", f"v{self.version}-rc*"],
                cwd=self.repo_root,
            )
            tags = [t.strip() for t in stdout.splitlines() if t.strip()] if rc == 0 else []
            if not tags:
                return "", PreflightCheckResult(
                    name,
                    False,
                    f"Cannot promote: no prior release candidate tags 'v{self.version}-rc*' found",
                )
            return max(tags), None

        return "unknown", None

    # -------------------------------------------------------------------------
    # 6. uv.lock freshness for release version bump
    # -------------------------------------------------------------------------
    def check_uv_lock_freshness(self) -> PreflightCheckResult:
        name = "uv.lock freshness for release version bump"
        backend_dir = self.repo_root / "backend"
        pyproject = backend_dir / "pyproject.toml"
        uv_lock = backend_dir / "uv.lock"

        if not pyproject.exists():
            return PreflightCheckResult(name, False, "backend/pyproject.toml does not exist")
        if not uv_lock.exists():
            return PreflightCheckResult(name, False, "backend/uv.lock does not exist")

        uv_bin = shutil.which("uv")
        if uv_bin:
            rc, stdout, stderr = self.run_cmd(
                ["uv", "lock", "--project", "backend", "--check"],
                cwd=self.repo_root,
                timeout=180,
            )
            if rc != 0:
                err_msg = (stderr or stdout).strip() or f"exit code {rc}"
                return PreflightCheckResult(
                    name,
                    False,
                    f"backend/uv.lock is stale relative to backend/pyproject.toml: {err_msg}",
                )
            return PreflightCheckResult(
                name,
                True,
                "backend/uv.lock is fresh and in sync with backend/pyproject.toml",
            )

        return PreflightCheckResult(
            name,
            True,
            "backend/uv.lock exists (uv binary not found on PATH for dynamic check)",
        )

    # -------------------------------------------------------------------------
    # 7. Release-freeze marker state valid and movable (FAR-2317 tag ruleset)
    # -------------------------------------------------------------------------
    def check_release_freeze_state(self) -> PreflightCheckResult:
        name = "Release-freeze marker state valid and movable (FAR-2317 tag ruleset)"

        # Check for active release-publication-hold (refused in cut and promote)
        rc_hold, _, hold_err = self.run_cmd(
            ["git", "ls-remote", "--exit-code", "origin", "refs/heads/release-publication-hold"],
            cwd=self.repo_root,
        )
        if rc_hold == 0:
            return PreflightCheckResult(
                name,
                False,
                "Active 'release-publication-hold' branch detected on origin; prior cut/promote left unresolved hold",
            )
        if rc_hold != 2:
            reason = hold_err.strip() or f"exit code {rc_hold}"
            return PreflightCheckResult(
                name,
                False,
                f"Could not determine 'release-publication-hold' state on origin: {reason}",
            )

        # Check release-freeze requirement for promote mode
        if self.mode == "promote":
            rc_freeze, _, freeze_err = self.run_cmd(
                ["git", "ls-remote", "--exit-code", "origin", "refs/heads/release-freeze"],
                cwd=self.repo_root,
            )
            if rc_freeze == 2:
                return PreflightCheckResult(
                    name,
                    False,
                    "Promotion requires an active 'release-freeze' branch, but none was found on origin",
                )
            if rc_freeze != 0:
                reason = freeze_err.strip() or f"exit code {rc_freeze}"
                return PreflightCheckResult(
                    name,
                    False,
                    f"Could not determine 'release-freeze' state on origin: {reason}",
                )

        freeze_note = ""
        if self.mode in ("cut", "recut"):
            freeze_note = " release-freeze will be established after the cut." if self.freeze else " freeze=false: the merge queue will NOT be paused by this release."

        return PreflightCheckResult(
            name,
            True,
            f"Release-freeze state valid for mode '{self.mode}' (no unresolved publication holds).{freeze_note}",
        )

    # -------------------------------------------------------------------------
    # 8. Windows native artifacts payload present when Windows is included
    # -------------------------------------------------------------------------
    def check_windows_native_artifacts(self) -> PreflightCheckResult:
        name = "Windows native artifacts payload present"
        if not self.include_windows:
            return PreflightCheckResult(
                name,
                True,
                "Skipped: the Windows native installer is Beta scope and include_windows=false, so no windows-artifacts payload is required",
            )
        if self.mode == "dry-run":
            return PreflightCheckResult(
                name,
                True,
                "Dry-run mode: native Windows packaging skipped by contract",
            )

        # FAR-3126: prove the payload for the EXACT release target, and compare
        # its digest. Any successful run, or any loose zip on disk, is not
        # evidence: both previously passed without naming a commit or digest.
        target_sha = self._resolve_target_sha().strip().lower()
        if not re.fullmatch(r"[0-9a-f]{7,40}", target_sha):
            return PreflightCheckResult(
                name,
                False,
                "Windows native artifacts payload cannot be verified: no exact target commit SHA could be resolved (CUT_SHA / GITHUB_SHA / git HEAD)",
            )

        raw_expected = self.env.get(_WINDOWS_PAYLOAD_SHA256_ENV, "").strip()
        expected_digest: str | None = None
        if raw_expected:
            expected_digest = _normalise_sha256(raw_expected)
            if not _SHA256_RE.fullmatch(expected_digest):
                return PreflightCheckResult(
                    name,
                    False,
                    f"{_WINDOWS_PAYLOAD_SHA256_ENV} is not a valid SHA-256 digest: {raw_expected!r}",
                )

        payload = self._find_local_windows_payload()
        if payload is not None:
            if expected_digest is None:
                return PreflightCheckResult(
                    name,
                    False,
                    f"Windows native artifacts payload '{payload.name}' found locally but no expected digest was supplied (set {_WINDOWS_PAYLOAD_SHA256_ENV}); a loose zip on disk is not provenance and cannot be accepted",
                )
            actual_digest = self._sha256_file(payload)
            if actual_digest != expected_digest:
                return PreflightCheckResult(
                    name,
                    False,
                    f"Windows native artifacts payload '{payload.name}' digest mismatch: expected {expected_digest}, got {actual_digest}",
                )
            return PreflightCheckResult(
                name,
                True,
                f"Windows native artifacts payload present locally ({payload.name}, {payload.stat().st_size} bytes) and matches expected sha256 {expected_digest}",
            )

        api_verdict = self._windows_payload_from_actions_api(target_sha, expected_digest, name)
        if api_verdict is not None:
            return api_verdict

        # Windows native packaging is Beta scope and is included only on opt-in:
        # the packaging job (FAR-2338) consumes this zip and real-host validation
        # (FAR-2250) runs the installer it produces, so an included cut/recut
        # without the payload would fail later in the release instead of here.
        return PreflightCheckResult(
            name,
            False,
            f"Windows native artifacts payload '{_WINDOWS_ARTIFACTS_ZIP}' is missing: no verified local zip and no "
            f"completed successful {_WINDOWS_ARTIFACTS_WORKFLOW} run with a matching artifact for target commit "
            f"{target_sha[:7]}. The Windows package (FAR-2338) is Beta scope and requires it when include_windows=true "
            f"for mode '{self.mode}'; real-host validation (FAR-2250) runs the installer it produces",
        )

    def _windows_payload_from_actions_api(self, target_sha: str, expected_digest: str | None, name: str) -> PreflightCheckResult | None:
        """Look up the windows-native-artifacts artifact for *target_sha*'s runs.

        Returns ``None`` only when CI context is absent or no matching successful
        run exists (the caller reports the fail-closed message). A failed query
        is a hard failure, never evidence of absence.
        """
        gh_token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")
        gh_repo = self.env.get("GITHUB_REPOSITORY")
        if not (gh_token and gh_repo):
            return None

        runs, query_error = self._query_windows_artifact_runs(target_sha, name)
        if query_error is not None:
            return query_error
        matched_runs = [run for run in runs if self._is_matching_windows_run(run, target_sha)]
        if not matched_runs:
            return None

        return self._matched_windows_run_verdict(matched_runs, target_sha, expected_digest, name, gh_repo)

    @staticmethod
    def _is_matching_windows_run(run: dict[str, object], target_sha: str) -> bool:
        if not str(run.get("headSha", "")).lower().startswith(target_sha):
            return False
        return run.get("status") == "completed" and run.get("conclusion") == "success"

    def _query_windows_artifact_runs(self, target_sha: str, name: str) -> tuple[list[dict[str, object]], PreflightCheckResult | None]:
        rc, stdout, stderr = self.run_cmd(
            [
                "gh",
                "run",
                "list",
                "--workflow",
                _WINDOWS_ARTIFACTS_WORKFLOW,
                "--commit",
                target_sha,
                "--limit",
                "20",
                "--json",
                "databaseId,headSha,status,conclusion",
            ],
            cwd=self.repo_root,
            env=self.env,
        )
        if rc != 0:
            reason = (stderr or stdout).strip() or f"exit code {rc}"
            return [], PreflightCheckResult(
                name,
                False,
                f"Could not query {_WINDOWS_ARTIFACTS_WORKFLOW} runs for target commit {target_sha[:7]}: {reason}",
            )
        try:
            parsed = json.loads(stdout) if stdout.strip() else []
        except json.JSONDecodeError:
            return [], PreflightCheckResult(
                name,
                False,
                f"Could not parse the {_WINDOWS_ARTIFACTS_WORKFLOW} run list for target commit {target_sha[:7]}",
            )
        if not isinstance(parsed, list):
            return [], None
        return [run for run in parsed if isinstance(run, dict)], None

    def _matched_windows_run_verdict(
        self,
        matched_runs: list[dict[str, object]],
        target_sha: str,
        expected_digest: str | None,
        name: str,
        gh_repo: str,
    ) -> PreflightCheckResult | None:
        last_mismatch = ""
        for run in matched_runs:
            run_id = str(run.get("databaseId", "") or "")
            if not run_id:
                continue
            verdict, mismatch = self._windows_run_verdict(run_id, target_sha, expected_digest, name, gh_repo)
            if verdict is not None:
                return verdict
            if mismatch:
                last_mismatch = mismatch
        if last_mismatch:
            return PreflightCheckResult(
                name,
                False,
                f"Windows native artifacts payload for target commit {target_sha[:7]} could not be matched: {last_mismatch}",
            )
        return None

    def _windows_run_verdict(
        self,
        run_id: str,
        target_sha: str,
        expected_digest: str | None,
        name: str,
        gh_repo: str,
    ) -> tuple[PreflightCheckResult | None, str]:
        """Return ``(verdict, mismatch)`` for one matched Actions run.

        A non-None verdict is terminal (pass or hard failure); otherwise the
        returned mismatch text lets the caller try the next matched run.
        """
        artifact, error = self._windows_artifact(run_id, gh_repo)
        if error is not None:
            return PreflightCheckResult(name, False, error), ""
        if artifact is None:
            return None, f"run {run_id} has no live '{_WINDOWS_ARTIFACTS_ARTIFACT}' artifact"
        wrapper_digest, digest_error = self._windows_artifact_archive_digest(artifact, run_id)
        if digest_error is not None:
            return PreflightCheckResult(name, False, digest_error), ""
        if expected_digest is None:
            details = (
                f"Windows native artifacts available for target commit {target_sha[:7]} from successful "
                f"{_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} (artifact '{_WINDOWS_ARTIFACTS_ARTIFACT}' "
                f"wrapper artifact archive sha256:{wrapper_digest}; inner '{_WINDOWS_ARTIFACTS_ZIP}' digest not compared "
                f"because {_WINDOWS_PAYLOAD_SHA256_ENV} was not supplied)"
            )
            return PreflightCheckResult(name, True, details), ""
        return self._windows_payload_match_verdict(artifact, run_id, target_sha, expected_digest, wrapper_digest, name, gh_repo)

    def _windows_payload_match_verdict(
        self,
        artifact: dict[str, object],
        run_id: str,
        target_sha: str,
        expected_digest: str,
        wrapper_digest: str | None,
        name: str,
        gh_repo: str,
    ) -> tuple[PreflightCheckResult | None, str]:
        # The Actions artifacts API ``digest`` is the SHA-256 of the WRAPPER
        # archive uploaded by actions/upload-artifact, not of the inner
        # windows-native-artifacts.zip that windows-artifacts.yml exports as
        # payload_sha256. Compare like for like by hashing the inner zip.
        payload_digest, payload_error = self._windows_payload_digest(artifact, run_id, gh_repo)
        if payload_error is not None:
            return PreflightCheckResult(name, False, payload_error), ""
        if payload_digest is None:
            return None, f"run {run_id} artifact has no readable inner '{_WINDOWS_ARTIFACTS_ZIP}' payload"
        if payload_digest != expected_digest:
            return (
                None,
                f"run {run_id} inner '{_WINDOWS_ARTIFACTS_ZIP}' sha256 {payload_digest} does not match expected {expected_digest} (wrapper artifact archive sha256 {wrapper_digest})",
            )
        details = (
            f"Windows native artifacts payload verified for target commit {target_sha[:7]} from successful "
            f"{_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} (artifact '{_WINDOWS_ARTIFACTS_ARTIFACT}' "
            f"inner '{_WINDOWS_ARTIFACTS_ZIP}' sha256:{payload_digest} matches expected {_WINDOWS_PAYLOAD_SHA256_ENV}; "
            f"wrapper artifact archive sha256:{wrapper_digest})"
        )
        return PreflightCheckResult(name, True, details), ""

    def _parse_windows_artifacts(self, stdout: str, run_id: str) -> tuple[list[object], str | None]:
        try:
            data = json.loads(stdout) if stdout.strip() else {}
        except json.JSONDecodeError:
            return [], f"Could not parse the artifacts of {_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id}"
        artifacts = data.get("artifacts") if isinstance(data, dict) else None
        if not isinstance(artifacts, list):
            return [], f"Could not read the artifacts list of {_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id}"
        return artifacts, None

    def _windows_artifact(self, run_id: str, gh_repo: str) -> tuple[dict[str, object] | None, str | None]:
        """Return ``(artifact, error)`` for the live payload artifact of one Actions run."""
        rc, stdout, stderr = self.run_cmd(
            ["gh", "api", f"repos/{gh_repo}/actions/runs/{run_id}/artifacts"],
            cwd=self.repo_root,
            env=self.env,
        )
        if rc != 0:
            reason = (stderr or stdout).strip() or f"exit code {rc}"
            return None, f"Could not read the artifacts of {_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id}: {reason}"
        artifacts, parse_error = self._parse_windows_artifacts(stdout, run_id)
        if parse_error is not None:
            return None, parse_error
        artifact = next(
            (candidate for candidate in artifacts if isinstance(candidate, dict) and candidate.get("name") == _WINDOWS_ARTIFACTS_ARTIFACT and candidate.get("expired") is not True),
            None,
        )
        return artifact, None

    def _windows_artifact_archive_digest(self, artifact: dict[str, object], run_id: str) -> tuple[str | None, str | None]:
        """Return the wrapper artifact archive digest reported by the Actions API."""
        raw_digest = str(artifact.get("digest") or "").strip()
        digest = _normalise_sha256(raw_digest)
        if not _SHA256_RE.fullmatch(digest):
            return None, (f"{_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} artifact '{_WINDOWS_ARTIFACTS_ARTIFACT}' has no valid digest (got {raw_digest!r})")
        return digest, None

    def _windows_payload_digest(self, artifact: dict[str, object], run_id: str, gh_repo: str) -> tuple[str | None, str | None]:
        """Download the artifact and hash the inner ``windows-native-artifacts.zip``.

        The API ``digest`` is the SHA-256 of the wrapper archive uploaded by
        ``actions/upload-artifact``, not of the inner payload zip whose digest
        windows-artifacts.yml exports as ``payload_sha256``. The expected
        ``WINDOWS_PAYLOAD_SHA256`` is that inner payload digest, so the wrapper
        must be downloaded and the inner zip hashed for a like-for-like check.
        Any download, extract or layout error fails closed.
        """
        artifact_id = str(artifact.get("id") or "").strip()
        if not artifact_id:
            return None, (f"{_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} artifact '{_WINDOWS_ARTIFACTS_ARTIFACT}' has no artifact id; cannot download the payload archive to verify {_WINDOWS_PAYLOAD_SHA256_ENV}")
        with tempfile.TemporaryDirectory(prefix="release-preflight-windows-artifact-") as tmpdir:
            archive_path = Path(tmpdir) / f"artifact-{artifact_id}.zip"
            rc, stdout, stderr = self.download_artifact(
                gh_repo,
                artifact_id,
                archive_path,
                cwd=self.repo_root,
                env=self.env,
                timeout=_WINDOWS_ARTIFACT_DOWNLOAD_TIMEOUT_SECONDS,
            )
            if rc != 0:
                reason = (stderr or stdout).strip() or f"exit code {rc}"
                return None, (f"Could not download {_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} artifact '{_WINDOWS_ARTIFACTS_ARTIFACT}' (id {artifact_id}): {reason}")
            return self._inner_windows_payload_digest(archive_path, run_id)

    @staticmethod
    def _inner_windows_payload_digest(archive_path: Path, run_id: str) -> tuple[str | None, str | None]:
        """Return the SHA-256 of the single inner payload zip in a wrapper archive."""
        try:
            with zipfile.ZipFile(archive_path) as archive:
                files = [info for info in archive.infolist() if not info.is_dir()]
                if len(files) != 1:
                    return None, (f"{_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} artifact archive layout is unexpected: expected a single inner '{_WINDOWS_ARTIFACTS_ZIP}', found {len(files)} file(s)")
                inner = files[0]
                inner_name = PurePosixPath(inner.filename.replace("\\", "/")).name
                if inner_name != _WINDOWS_ARTIFACTS_ZIP:
                    return None, (f"{_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} artifact archive layout is unexpected: expected inner '{_WINDOWS_ARTIFACTS_ZIP}', found '{inner.filename}'")
                digest = hashlib.sha256()
                with archive.open(inner) as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                return digest.hexdigest(), None
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            OSError,
            EOFError,
            RuntimeError,
            ValueError,
            zlib.error,
        ) as exc:
            return None, (f"Could not read the downloaded {_WINDOWS_ARTIFACTS_WORKFLOW} run {run_id} artifact archive: {exc}")

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _find_local_windows_payload(self) -> Path | None:
        """Return the first non-empty local Windows artifacts zip, if any."""
        local_payloads = [
            self.repo_root / _WINDOWS_ARTIFACTS_ZIP,
            self.repo_root / "windows-artifacts" / _WINDOWS_ARTIFACTS_ZIP,
            self.repo_root / "deploy" / "windows" / _WINDOWS_ARTIFACTS_ZIP,
        ]
        for payload in local_payloads:
            if payload.exists() and payload.stat().st_size > 0:
                return payload
        return None

    # -------------------------------------------------------------------------
    # 9. Release secrets (always) + Azure Trusted Signing secrets (Windows only)
    # -------------------------------------------------------------------------
    def check_azure_signing_secrets(self) -> PreflightCheckResult:
        name = "Azure Trusted Signing secrets presence"
        windows_signing_secrets = [
            "AZURE_CLIENT_ID",
            "AZURE_TENANT_ID",
            "AZURE_SUBSCRIPTION_ID",
        ]
        release_secret_sources = {
            "BUNDLE_MANIFEST_SIGNING_KEY": ("BUNDLE_MANIFEST_SIGNING_KEY",),
            # FARNA_CONTROL_RELEASE_PR_TOKEN is canonical. Keep both historical
            # spellings as fallbacks while callers migrate their workflow env.
            "FARNA_CONTROL_RELEASE_PR_TOKEN": (
                "FARNA_CONTROL_RELEASE_PR_TOKEN",
                "FARNA_CONTROL_RELEASE_PR_TOKEN",
                "FARNA_CONTROL_RELEASE_PR_TOKEN",
            ),
        }

        release_secrets = list(release_secret_sources)
        resolved_release_secrets = {canonical: next((self.env.get(source) for source in sources if self.env.get(source)), None) for canonical, sources in release_secret_sources.items()}

        if self.mode == "dry-run":
            all_missing = [secret for secret in windows_signing_secrets + release_secrets if not self.env.get(secret) and resolved_release_secrets.get(secret) is None]
            if all_missing:
                return PreflightCheckResult(
                    name,
                    True,
                    f"Dry-run mode: signing secrets not required (unconfigured: {', '.join(all_missing)}; values redacted)",
                )
            return PreflightCheckResult(
                name,
                True,
                "All signing and release secrets configured (values redacted)",
            )

        # The two release secrets are required on EVERY release path, whether or
        # not Windows is included: bundle-release.yml hard-fails on an unsigned
        # manifest, and FARNA_CONTROL_RELEASE_PR_TOKEN drives the cut/promote PRs.
        # Only the Azure Trusted Signing secrets belong to the Windows job
        # (windows-installer.yml), which runs only when Windows is included.
        windows_packaging_required = self.include_windows and self.mode in ("cut", "recut")

        missing_release = [s for s in release_secrets if resolved_release_secrets[s] is None]
        missing_windows = [s for s in windows_signing_secrets if not self.env.get(s)] if windows_packaging_required else []
        if missing_windows or missing_release:
            # The check name is historical (it began as the Azure signing gate),
            # so the failure text has to say WHICH kind of secret is missing:
            # release secrets are required on every release path, the Azure
            # Trusted Signing credentials only when a Windows installer is built.
            missing_parts: list[str] = []
            if missing_release:
                missing_parts.append(f"Missing required release secret(s): {', '.join(missing_release)}")
            if missing_windows:
                missing_parts.append(f"Missing required Azure Trusted Signing secret(s): {', '.join(missing_windows)}")
            return PreflightCheckResult(
                name,
                False,
                f"{' | '.join(missing_parts)} (values redacted)",
            )

        if not windows_packaging_required:
            reason = "Windows native signing is Beta scope and include_windows=false" if not self.include_windows else f"mode '{self.mode}' does not build or sign a Windows installer"
            return PreflightCheckResult(
                name,
                True,
                f"Release secrets present (values redacted); Azure Trusted Signing secrets not required: {reason}",
            )

        return PreflightCheckResult(
            name,
            True,
            "All required Azure Trusted Signing and release secrets are configured (values redacted)",
        )

    # -------------------------------------------------------------------------
    # 10. Helm chart artefact validation
    # -------------------------------------------------------------------------
    def check_helm_chart(self) -> PreflightCheckResult:
        name = "Helm chart artefact validation"
        chart_dir = self.repo_root / "deploy" / "helm" / "farna-control"
        if not chart_dir.is_dir():
            return PreflightCheckResult(name, False, "deploy/helm/farna-control chart directory is missing")

        required_files = ("Chart.yaml", "values.yaml")
        missing = [filename for filename in required_files if not (chart_dir / filename).is_file()]
        if missing:
            return PreflightCheckResult(
                name,
                False,
                f"Helm chart is malformed: missing required file(s): {', '.join(missing)}",
            )

        # `helm lint` needs a local helm binary; like k8s-conformance.yml, the
        # lint is deferred to CI when it is absent rather than treated as a
        # failure. No live cluster is required or contacted.
        helm_bin = shutil.which("helm")
        if not helm_bin:
            return PreflightCheckResult(
                name,
                True,
                "Helm chart files are present; helm is not installed locally, so helm lint is deferred to CI",
            )

        rc, stdout, stderr = self.run_cmd([helm_bin, "lint", str(chart_dir)], cwd=self.repo_root, timeout=180)
        if rc != 0:
            reason = (stderr or stdout).strip() or f"exit code {rc}"
            return PreflightCheckResult(name, False, f"helm lint failed for deploy/helm/farna-control: {reason}")
        return PreflightCheckResult(name, True, "Helm chart files are present and helm lint passed")

    # -------------------------------------------------------------------------
    # 11. Branch merge-conflict check against main
    # -------------------------------------------------------------------------
    def check_merge_conflicts(self) -> PreflightCheckResult:
        name = "Branch merge-conflict check against main"
        # Verify origin/main exists or can be resolved
        rc, _, _ = self.run_cmd(["git", "rev-parse", "--verify", "--quiet", "origin/main"], cwd=self.repo_root)
        baseline = "origin/main" if rc == 0 else "main"

        rc_base, base_sha, _ = self.run_cmd(["git", "merge-base", baseline, "HEAD"], cwd=self.repo_root)
        if rc_base != 0:
            return PreflightCheckResult(
                name,
                True,
                f"Cannot compute merge-base with {baseline}; merge-conflict check skipped",
            )

        if self._is_head_on_baseline(base_sha.strip(), baseline):
            return PreflightCheckResult(
                name,
                True,
                f"Clean branch state against {baseline} (no divergent commits)",
            )

        conflict = self._merge_tree_conflict(baseline, base_sha.strip(), name)
        if conflict is not None:
            return conflict

        return PreflightCheckResult(
            name,
            True,
            f"Branch has no merge conflicts against {baseline}",
        )

    def _is_head_on_baseline(self, base_sha: str, baseline: str) -> bool:
        rc_head, head_sha, _ = self.run_cmd(["git", "rev-parse", "HEAD"], cwd=self.repo_root)
        head_sha = head_sha.strip() if rc_head == 0 else ""
        rc_target, target_sha, _ = self.run_cmd(["git", "rev-parse", baseline], cwd=self.repo_root)
        target_sha = target_sha.strip() if rc_target == 0 else ""
        return base_sha in (head_sha, target_sha)

    def _merge_tree_conflict(self, baseline: str, base_sha: str, name: str) -> PreflightCheckResult | None:
        """Return a conflict/error result, or ``None`` when the merge is clean.

        `git merge-tree --write-tree` exits 1 when the merge conflicts and
        prints the resulting tree OID followed by the conflicted paths (with
        --name-only), a blank line, then informational messages. Any other
        non-zero exit is a real error (for example an older git that lacks
        --write-tree exits 129), which falls back to the deprecated 3-arg
        form. A git error on the fallback path is a hard failure, never a
        silent pass: a gate that cannot determine the merge state must fail
        closed.
        """
        rc_mt, mt_out, mt_err = self.run_cmd(
            ["git", "merge-tree", "--write-tree", "--name-only", baseline, "HEAD"],
            cwd=self.repo_root,
        )
        if rc_mt == 1:
            conflicts = self._parse_merge_tree_conflicts(mt_out)
            if not conflicts:
                return PreflightCheckResult(
                    name,
                    False,
                    f"Merge conflicts detected against {baseline} (git merge-tree reported a conflicted merge)",
                )
            return PreflightCheckResult(
                name,
                False,
                f"Merge conflicts detected against {baseline} in {len(conflicts)} path(s): {', '.join(conflicts[:5])}",
            )
        if rc_mt == 0:
            return None
        return self._merge_tree_fallback(baseline, base_sha, mt_err, name)

    def _merge_tree_fallback(self, baseline: str, base_sha: str, mt_err: str, name: str) -> PreflightCheckResult | None:
        """Run the deprecated 3-arg merge-tree form on older git."""
        rc_mt3, mt3_out, mt3_err = self.run_cmd(
            ["git", "merge-tree", base_sha, "HEAD", baseline],
            cwd=self.repo_root,
        )
        if rc_mt3 != 0:
            reason = (mt3_err or mt3_out or mt_err).strip() or f"exit code {rc_mt3}"
            return PreflightCheckResult(
                name,
                False,
                f"Unable to determine merge state against {baseline}: git merge-tree failed ({reason})",
            )
        if "<<<<<<<" in mt3_out:
            return PreflightCheckResult(
                name,
                False,
                f"Merge conflicts detected against {baseline} in 3-way merge",
            )
        return None

    @staticmethod
    def _parse_merge_tree_conflicts(output: str) -> list[str]:
        """Extract conflicted paths from `git merge-tree --write-tree` output.

        The first line is the merged-tree OID; conflicted paths follow until a
        blank line, after which informational conflict messages are printed.
        A clean merge emits only the tree OID.
        """
        lines = [line.strip() for line in output.splitlines()]
        conflicts: list[str] = []
        for line in lines[1:]:
            if not line:
                break
            conflicts.append(line)
        return conflicts

    # -------------------------------------------------------------------------
    # 12. Signing canary green on main (FAR-3125)
    # -------------------------------------------------------------------------
    def check_signing_canary(self) -> PreflightCheckResult:
        """Refuse a real signed release unless the latest canary on main is green.

        The signing canary is the nightly proof that Azure Artifact Signing works
        from CI. A real signed release (cut/recut/promote) requires the latest
        ``signing-canary.yml`` run on ``main`` to have completed successfully.
        Fails closed on every unknown state: a missing token/repo, a failed
        query, unparseable output, no run, an incomplete run or a non-success
        conclusion all refuse the release. Dry-run/contract-only rehearsal is
        exempt because it publishes and signs nothing.
        """
        name = "Signing canary green on main"
        if self.mode == "dry-run":
            return PreflightCheckResult(
                name,
                True,
                "Dry-run mode: signing canary precondition exempt (contract-only rehearsal publishes and signs nothing)",
            )

        gh_token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")
        gh_repo = self.env.get("GITHUB_REPOSITORY")
        if not (gh_token and gh_repo):
            return PreflightCheckResult(
                name,
                False,
                "Cannot verify the signing canary: GH_TOKEN/GITHUB_TOKEN and GITHUB_REPOSITORY are required to read the latest signing-canary.yml run on main; refusing a real signed release without a green signing self-test",
            )

        rc, stdout, stderr = self.run_cmd(
            [
                "gh",
                "run",
                "list",
                "--repo",
                gh_repo,
                "--workflow",
                "signing-canary.yml",
                "--branch",
                "main",
                "--limit",
                "1",
                "--json",
                "databaseId,status,conclusion",
            ],
            cwd=self.repo_root,
            env=self.env,
        )
        if rc != 0:
            reason = (stderr or stdout).strip() or f"exit code {rc}"
            return PreflightCheckResult(
                name,
                False,
                f"Could not query the latest signing-canary.yml run on main: {reason}; refusing a real signed release",
            )

        latest = self._parse_latest_canary_run(name, stdout)
        if isinstance(latest, PreflightCheckResult):
            return latest
        return self._evaluate_canary_run(name, latest)

    @staticmethod
    def _parse_latest_canary_run(name: str, stdout: str) -> PreflightCheckResult | dict[str, object]:
        try:
            runs = json.loads(stdout) if stdout.strip() else []
        except json.JSONDecodeError:
            return PreflightCheckResult(
                name,
                False,
                "Could not parse the latest signing-canary.yml run on main; refusing a real signed release",
            )
        if not isinstance(runs, list) or not runs:
            return PreflightCheckResult(
                name,
                False,
                "No signing-canary.yml run was found on main; refusing a real signed release without a green signing self-test",
            )

        latest = runs[0]
        if not isinstance(latest, dict):
            return PreflightCheckResult(
                name,
                False,
                "Could not read the latest signing-canary.yml run on main; refusing a real signed release",
            )
        return latest

    @staticmethod
    def _evaluate_canary_run(name: str, latest: dict[str, object]) -> PreflightCheckResult:
        run_id = str(latest.get("databaseId", "") or "")
        status = str(latest.get("status") or "").lower()
        conclusion = latest.get("conclusion")
        label = f"run {run_id}" if run_id else "latest run"
        if status == "completed" and conclusion == "success":
            return PreflightCheckResult(
                name,
                True,
                f"Latest signing-canary.yml run on main succeeded ({label})",
            )
        if status != "completed":
            return PreflightCheckResult(
                name,
                False,
                f"Latest signing-canary.yml run on main is not completed ({label}, status: {status or 'unknown'}, conclusion: {conclusion}); refusing a real signed release",
            )
        return PreflightCheckResult(
            name,
            False,
            f"Latest signing-canary.yml run on main is not successful ({label}, conclusion: {conclusion}); refusing a real signed release",
        )

    # -------------------------------------------------------------------------
    # Orchestration & Summary
    # -------------------------------------------------------------------------
    def run_all_checks(self) -> list[PreflightCheckResult]:
        """Execute all 12 preflight checks and report every result."""
        checks: list[Callable[[], PreflightCheckResult]] = [
            self.check_schema_freshness,
            self.check_macos_installer_inputs,
            self.check_inno_setup_availability,
            self.check_ghcr_and_buildx,
            self.check_rc_tag_propagation,
            self.check_uv_lock_freshness,
            self.check_release_freeze_state,
            self.check_windows_native_artifacts,
            self.check_azure_signing_secrets,
            self.check_helm_chart,
            self.check_merge_conflicts,
            self.check_signing_canary,
        ]

        results: list[PreflightCheckResult] = []
        for check_fn in checks:
            try:
                res = check_fn()
            except Exception as exc:
                check_name = getattr(check_fn, "__name__", "unknown_check").replace("check_", "").replace("_", " ")
                res = PreflightCheckResult(check_name, False, f"Unexpected exception during check: {exc}")
            results.append(res)
            status_tag = "PASS" if res.passed else "FAIL"
            print(f"[{status_tag}] {res.name}: {res.details}", file=sys.stderr)

        return results

    @staticmethod
    def format_markdown_summary(results: list[PreflightCheckResult]) -> str:
        """Format check results as a GitHub step summary table."""
        lines = [
            "## Release Preflight Gate Summary",
            "",
            "| Check | Status | Details |",
            "|---|:---:|---|",
        ]
        for r in results:
            icon = "✅ PASS" if r.passed else "❌ FAIL"
            # Escape pipe characters in details for table formatting
            sanitized_details = r.details.replace("|", "\\|")
            lines.append(f"| {r.name} | {icon} | {sanitized_details} |")

        failed = [r.name for r in results if not r.passed]
        lines.append("")
        if failed:
            lines.append(f"> ❌ **Preflight Gate FAILED**: {len(failed)} of {len(results)} checks failed:")
            lines.extend(f"> - **{f}**" for f in failed)
        else:
            lines.append(f"> ✅ **Preflight Gate PASSED**: All {len(results)} checks passed successfully.")

        return "\n".join(lines) + "\n"


#: Allowlisted character set for a caller-supplied step-summary path.
#:
#: The destination is externally controlled (a CLI argument defaulting to
#: ``$GITHUB_STEP_SUMMARY``), so it is a path-injection sink (CWE-22). Only
#: letters, digits, dot, underscore, hyphen, an optional drive prefix and the
#: path separator are allowed: no whitespace, glob, control or shell
#: metacharacters can survive the match.
_SUMMARY_PATH_RE = re.compile(r"(?:[A-Za-z]:/)?/?(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")


def _safe_summary_path(value: str) -> str | None:
    """Return *value* only when it is a safe, traversal-free summary path.

    Rejects any ``..`` component outright and requires the remainder to match
    the narrow ``_SUMMARY_PATH_RE`` allowlist. The value returned is the
    regex-bounded match, so the taint analyser no longer tracks the raw
    caller-supplied string into the filesystem write. Returns ``None`` when the
    path is empty or unsafe.

    Windows separators are normalised to ``/`` before validation, because a
    Windows runner's ``$GITHUB_STEP_SUMMARY`` is a backslash path (``open()``
    accepts either separator there). Traversal is checked on the normalised
    form so a ``..\\`` component cannot slip past a POSIX-only parts split.
    """
    if not value:
        return None
    normalised = value.replace("\\", "/")
    if ".." in Path(normalised).parts:
        return None
    matched = _SUMMARY_PATH_RE.fullmatch(normalised)
    return matched.group(0) if matched else None


def _env_include_windows(env: Mapping[str, str] | None = None) -> bool:
    """Return the ``include_windows`` default from the environment.

    ``INCLUDE_WINDOWS`` is the name every release-workflow step declares in its
    ``env:`` block, so the script reads the same name the workflow sets. The
    longer ``RELEASE_INCLUDE_WINDOWS`` is still honoured as a fallback for
    existing callers, but only when ``INCLUDE_WINDOWS`` is unset — a declared
    ``INCLUDE_WINDOWS=false`` is not overridden by a stale sibling variable.
    """
    source = os.environ if env is None else env
    for key in ("INCLUDE_WINDOWS", "RELEASE_INCLUDE_WINDOWS"):
        raw = source.get(key)
        if raw is not None:
            return raw.strip().lower() == "true"
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        default=os.environ.get("RELEASE_MODE", "dry-run"),
        help="Release mode: cut, recut, promote, dry-run (default: $RELEASE_MODE or dry-run)",
    )
    parser.add_argument(
        "--version",
        default=os.environ.get("RELEASE_VERSION", ""),
        help="Target version in X.Y.Z form (default: $RELEASE_VERSION)",
    )
    parser.add_argument(
        "--freeze",
        action="store_true",
        default=os.environ.get("RELEASE_FREEZE", "false").lower() == "true",
        help="Release freeze flag (default: $RELEASE_FREEZE == true)",
    )
    parser.add_argument(
        "--include-windows",
        action="store_true",
        default=_env_include_windows(),
        help=("Require the Beta-scope Windows native installer inputs (default: $INCLUDE_WINDOWS == true, falling back to $RELEASE_INCLUDE_WINDOWS)"),
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Path to repository root",
    )
    parser.add_argument(
        "--summary-file",
        default=os.environ.get("GITHUB_STEP_SUMMARY"),
        help="File path to write GitHub step summary table",
    )

    args = parser.parse_args(argv)

    checker = ReleasePreflightChecker(
        mode=args.mode,
        version=args.version,
        freeze=args.freeze,
        include_windows=args.include_windows,
        repo_root=args.repo_root,
    )

    print(
        f"--- Starting Release Preflight Gate (mode={checker.mode}, version={checker.version or 'unset'}, include_windows={str(checker.include_windows).lower()}) ---",
        file=sys.stderr,
    )

    results = checker.run_all_checks()
    summary_md = checker.format_markdown_summary(results)

    if args.summary_file:
        summary_path = _safe_summary_path(args.summary_file)
        if summary_path is None:
            print(
                f"Warning: refusing to write summary to unsafe path: {args.summary_file!r}",
                file=sys.stderr,
            )
        else:
            try:
                with Path(summary_path).open("a", encoding="utf-8") as f:
                    f.write(summary_md)
            except OSError as exc:
                print(f"Warning: could not write summary to {summary_path}: {exc}", file=sys.stderr)

    failed_checks = [r.name for r in results if not r.passed]
    if failed_checks:
        print("\n========================================================", file=sys.stderr)
        print(f"PREFLIGHT FAILED: {len(failed_checks)} check(s) failed:", file=sys.stderr)
        for name in failed_checks:
            print(f"  * {name}", file=sys.stderr)
        print("========================================================\n", file=sys.stderr)
        return 1

    print("\n========================================================", file=sys.stderr)
    print("PREFLIGHT PASSED: All checks passed successfully.", file=sys.stderr)
    print("========================================================\n", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
