#!/usr/bin/env python3
"""Execute and verify the TypeScript supported-stack proof cell (STACK-05).

The proof cell ``typescript-pnpm-vitest-base`` is proved end to end against the
committed TypeScript fixture repository under
``backend/tests/fixtures/typescript_supported_stack/fixture``. This script:

1. probes the fixture with the real repository probe for the
   ``typescript-pnpm-vitest`` stack tuple, requiring a passing probe with the
   derived pnpm toolchain, vitest test and eslint lint commands;
2. copies the fixture to an isolated temporary directory and executes the
   exact probe-discovered commands (``pnpm install --frozen-lockfile``,
   ``pnpm exec vitest run``, ``pnpm exec eslint .``) against the pinned
   versions from the tuple (TypeScript 6.0.2, pnpm 12.31.0, vitest 5.1.2,
   eslint 10.17.0) on Node 26;
3. records a receipt with the exact command, exit code, observed evidence and
   per-field provenance records (derived commands, observed facts, unavailable
   unclaimed items), plus the shared reference-stack conformance-kit proof;
4. writes or verifies ``backend/tests/fixtures/typescript_supported_stack/receipt.json``.

Usage::

    python scripts/run_typescript_stack_proof.py --write   # execute and write receipt
    python scripts/run_typescript_stack_proof.py --verify  # verify committed receipt
    python scripts/run_typescript_stack_proof.py           # execute and print receipt

The command exits 0 only when every conformance check passes and the committed
receipt verifies. A failed command, a version mismatch, a missing toolchain or a
tampered receipt fails closed with exit 1. The receipt never claims the governed
ticket-to-PR run (WIZ-05) or the TypeScript Instance rules projection
(RULES-04); both are recorded as unavailable with their reasons.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_SRC = REPO_ROOT / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from farna.canonical_json import canonical_json_bytes
from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord
from farna.core.repository_probe import (
    TYPESCRIPT_PNPM_VITEST_PROBE_METHOD,
    TYPESCRIPT_PNPM_VITEST_STACK_ID,
    CommandRole,
    ProbeOutcome,
    RepositoryProbeResult,
    probe_repository_path,
)
from farna.reference_stack import install_reference_stack
from farna.version_manifest import ProofCell, StackTuple, VersionManifest, load_manifest

PROOF_CELL_ID: Final[str] = "typescript-pnpm-vitest-base"
PROOF_CELL_KIND: Final[str] = "base_end_to_end"
RECEIPT_SCHEMA: Final[str] = "farna.supported-stack-proof-receipt/1.0"
FIXTURE_RELATIVE_PATH: Final[str] = "backend/tests/fixtures/typescript_supported_stack/fixture"
RECEIPT_RELATIVE_PATH: Final[str] = "backend/tests/fixtures/typescript_supported_stack/receipt.json"
FIXTURE_ROOT: Final[Path] = REPO_ROOT / FIXTURE_RELATIVE_PATH
RECEIPT_PATH: Final[Path] = REPO_ROOT / RECEIPT_RELATIVE_PATH
DEFAULT_TIMEOUT_SECONDS: Final[int] = 300
SMALL_TIMEOUT_SECONDS: Final[int] = 60
INSTALL_TIMEOUT_SECONDS: Final[int] = 180
EXPECTED_COMMANDS: Final[dict[str, str]] = {
    CommandRole.TOOLCHAIN.value: "pnpm install --frozen-lockfile",
    CommandRole.TEST.value: "pnpm exec vitest run",
    CommandRole.LINT.value: "pnpm exec eslint .",
}
CONFORMANCE_CHECK_IDS: Final[tuple[str, ...]] = (
    "tuple_versions_match_fixture_pins",
    "repository_probe_passes_with_derived_commands",
    "toolchain_command_exit_zero",
    "test_command_exit_zero",
    "lint_command_exit_zero",
    "installed_tool_versions_match_tuple_pins",
    "node_runtime_matches_support_window",
    "typescript_compiler_typecheck_exit_zero",
    "shared_reference_stack_conformance_kit_passed",
)
UNCLAIMED_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    (
        "governed_ticket_to_pr_run",
        "The governed ticket-to-PR run and its first-run receipt on this tuple are a separate v1 acceptance item tracked by WIZ-05; this proof cell does not execute or claim them.",
    ),
    (
        "typescript_workspace_rules_projection",
        "The TypeScript Instance rules projection fixture is a separate v1 acceptance item tracked by RULES-04; this proof cell does not execute or claim it.",
    ),
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_NODE_MAJOR = re.compile(r"Node\s+(\d+)")
_INSTALLED_PACKAGES = ("typescript", "vitest", "eslint")
_PACKAGE_JSON: Final[str] = "package.json"
_WINDOWS_SHIM_SUFFIXES: Final[frozenset[str]] = frozenset({".cmd", ".bat"})
_CMD_EXE: Final[str] = "cmd.exe"
_VERSION_FLAG: Final[str] = "--version"


class StackProofError(RuntimeError):
    """The TypeScript supported-stack proof could not be executed or verified."""


def _observed(field: str, value: Any) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.OBSERVED, value=value)


def _derived(field: str, value: Any, method: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.DERIVED, value=value, method=method)


def _unavailable(field: str, reason: str) -> ProvenanceRecord:
    return ProvenanceRecord(field=field, provenance_class=ProvenanceClass.UNAVAILABLE, reason=reason)


def _record_dict(record: ProvenanceRecord) -> dict[str, Any]:
    return record.model_dump(mode="json", exclude_none=True)


def canonical_digest(payload: Mapping[str, Any]) -> str:
    """Return the canonical sha256 digest of a JSON-compatible payload."""
    return f"sha256:{hashlib.sha256(canonical_json_bytes(payload)).hexdigest()}"


def receipt_body(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Return the receipt without its self-referential digest field."""
    return {key: value for key, value in receipt.items() if key != "receipt_digest"}


def fixture_tree_digest(root: Path) -> str:
    """Return a stable digest over every committed fixture file path and content."""
    if not root.is_dir():
        raise StackProofError(f"fixture repository {root} does not exist or is not a directory")
    digest = hashlib.sha256()
    files = sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
    for relative in files:
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256((root / relative).read_bytes()).hexdigest().encode("ascii"))  # NOSONAR pythonsecurity:S8707: root is the committed fixture directory or the operator-selected --fixture CLI path, and every relative entry comes from rglob over that root
        digest.update(b"\n")
    return f"sha256:{digest.hexdigest()}"


def fixture_pin_versions(fixture_root: Path) -> dict[str, str]:
    """Read the exact tuple pins from the fixture's package.json and pnpm-lock.yaml."""
    package_path = fixture_root / _PACKAGE_JSON
    lock_path = fixture_root / "pnpm-lock.yaml"
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707: package_path is the operator-selected --fixture root's package.json, not untrusted input
    except (OSError, json.JSONDecodeError) as exc:
        raise StackProofError(f"could not read fixture package.json: {exc}") from exc
    package_manager = package.get("packageManager") if isinstance(package, dict) else None
    if not isinstance(package_manager, str) or not package_manager.startswith("pnpm@") or len(package_manager) <= len("pnpm@"):
        raise StackProofError("fixture package.json must declare an exact pnpm packageManager entry")
    try:
        documents = list(yaml.safe_load_all(lock_path.read_text(encoding="utf-8")))  # NOSONAR pythonsecurity:S8707: lock_path is the operator-selected --fixture root's pnpm-lock.yaml, not untrusted input
    except (OSError, yaml.YAMLError) as exc:
        raise StackProofError(f"could not read fixture pnpm-lock.yaml: {exc}") from exc
    lock = next((document for document in documents if isinstance(document, dict) and "settings" in document), None)
    if lock is None:
        raise StackProofError("fixture pnpm-lock.yaml has no settings lock document")
    try:
        dev_dependencies = lock["importers"]["."]["devDependencies"]
        typescript_version = str(dev_dependencies["typescript"]["version"]).rsplit("@", maxsplit=1)[-1]
        vitest_version = str(dev_dependencies["vitest"]["version"]).split("(", maxsplit=1)[0]
        eslint_version = str(dev_dependencies["eslint"]["version"]).split("(", maxsplit=1)[0]
    except (KeyError, TypeError) as exc:
        raise StackProofError(f"fixture pnpm-lock.yaml is missing exact dev dependency pins: {exc}") from exc
    pnpm_version = package_manager.split("@", maxsplit=1)[1]
    packages = lock.get("packages", {})
    if not isinstance(packages, dict):
        raise StackProofError("fixture pnpm-lock.yaml has no packages table")
    for required in (f"@typescript/typescript6@{typescript_version}", f"vitest@{vitest_version}", f"eslint@{eslint_version}"):
        if required not in packages:
            raise StackProofError(f"fixture pnpm-lock.yaml does not pin {required}")
    return {
        "language": typescript_version,
        "toolchain": pnpm_version,
        "package_manager": pnpm_version,
        "test": vitest_version,
        "lint": eslint_version,
    }


def support_window_node_major(support_window: str) -> int:
    """Return the Node major recorded in the tuple's support window."""
    match = _NODE_MAJOR.search(support_window)
    if match is None:
        raise StackProofError(f"support window {support_window!r} does not name a Node major")
    return int(match.group(1))


def _normalised_output(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip()


def _summary_lines(output: str, patterns: Sequence[re.Pattern[str]]) -> list[str]:
    lines: list[str] = []
    for raw_line in _normalised_output(output).splitlines():
        collapsed = re.sub(r"[ \t]+", " ", raw_line).strip()
        if any(regex.search(collapsed) for regex in patterns):
            lines.append(collapsed)
    return lines


def _is_windows_shim(path: str) -> bool:
    """Return whether *path* names a Windows ``.cmd``/``.bat`` shim."""
    return Path(path).suffix.lower() in _WINDOWS_SHIM_SUFFIXES


def _quote_cmd_token(token: str) -> str:
    """Quote one token for a raw ``cmd.exe /d /s /c`` command line."""
    if '"' in token:
        raise StackProofError(f"argument {token!r} contains a double quote that cannot be passed safely through cmd.exe")
    if "%" in token:
        raise StackProofError(f"argument {token!r} contains a percent sign that cmd.exe would expand as a variable")
    needs_quoting = not token or any(character in token for character in " \t\n\v&|<>^()")
    if needs_quoting and token.endswith("\\"):
        raise StackProofError(f"argument {token!r} ends with a backslash that would escape its closing quote")
    if needs_quoting:
        return f'"{token}"'
    return token


def resolve_tool_command(argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> list[str]:
    """Return argv tokens that launch the command on every platform.

    Windows ``CreateProcess`` cannot execute a ``.cmd``/``.bat`` shim such as
    ``pnpm.CMD`` directly (``WinError 193``). Resolve the executable against the
    provided ``PATH`` and route a ``.cmd``/``.bat`` shim through
    ``cmd.exe /d /s /c`` with a single quoted script token. POSIX commands pass
    through unchanged.
    """
    parts = list(argv)
    if not parts:
        raise StackProofError("cannot execute an empty command")
    executable = parts[0]
    resolved = executable
    if not _is_windows_shim(executable):
        search_path = env.get("PATH", "") if env is not None else None
        resolved = shutil.which(executable, path=search_path) or executable
    if _is_windows_shim(resolved):
        comspec = (env.get("COMSPEC") if env is not None else None) or os.environ.get("COMSPEC") or _CMD_EXE
        script = " ".join(_quote_cmd_token(part) for part in [resolved, *parts[1:]])
        return [comspec, "/d", "/s", "/c", script]
    return [resolved, *parts[1:]]


def _is_cmd_wrapper(command: Sequence[str]) -> bool:
    """Return whether *command* is a ``cmd.exe /d /s /c <script>`` wrapper."""
    if len(command) != 5:
        return False
    interpreter = command[0].replace("\\", "/").rsplit("/", maxsplit=1)[-1].strip('"').lower()
    return interpreter in {"cmd", "cmd.exe"} and [token.lower() for token in command[1:4]] == ["/d", "/s", "/c"]


def _process_command(command: Sequence[str]) -> str | list[str]:
    """Return the ``subprocess`` args object for a resolved command.

    A ``cmd.exe /d /s /c <script>`` wrapper is handed to ``CreateProcess`` as
    one raw command line: ``subprocess`` re-quotes an argv list with
    ``list2cmdline`` (backslash-escaping the script's inner quotes), which
    ``cmd.exe`` does not parse as an argument vector and which strips the wrong
    quote pair when a path or argument contains spaces or parentheses. The
    script is wrapped in one outer quote pair per ``/s /c``'s documented
    stripping rule. Every other command stays an argv list.
    """
    if _is_cmd_wrapper(command):
        interpreter = subprocess.list2cmdline([command[0]])
        return f'{interpreter} /d /s /c "{command[4]}"'
    return list(command)


def _run_command(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout_seconds: int) -> subprocess.CompletedProcess[str]:
    command = _process_command(resolve_tool_command(argv, env=env))
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise StackProofError(f"command {' '.join(argv)!r} timed out after {timeout_seconds}s") from exc
    except OSError as exc:
        raise StackProofError(f"command {' '.join(argv)!r} could not be executed: {exc}") from exc


def _version_output(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout_seconds: int, label: str) -> str:
    completed = _run_command(argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds)
    if completed.returncode != 0:
        raise StackProofError(f"{label} command {' '.join(argv)!r} exited {completed.returncode}: {_normalised_output(completed.stderr)}")
    return _normalised_output(completed.stdout)


def _resolve_pnpm(workdir: Path, pinned_version: str, timeout_seconds: int) -> tuple[dict[str, str], ProvenanceRecord]:
    """Return an execution environment whose ``pnpm`` command is the pinned version."""
    base_env = dict(os.environ)
    base_env["NO_COLOR"] = "1"
    smaller_timeout = min(timeout_seconds, SMALL_TIMEOUT_SECONDS)
    on_path = shutil.which("pnpm")
    if on_path is not None:
        try:
            probe: subprocess.CompletedProcess[str] | None = _run_command(
                ["pnpm", _VERSION_FLAG],
                cwd=workdir,
                env=base_env,
                timeout_seconds=smaller_timeout,
            )
        except StackProofError:
            probe = None
        if probe is not None and probe.returncode == 0 and _normalised_output(probe.stdout).splitlines()[-1:] == [pinned_version]:
            return base_env, _observed("toolchain.pnpm.resolution", f"pnpm {pinned_version} resolved from PATH in the fixture directory")
    npm = shutil.which("npm")
    if npm is None:
        raise StackProofError(f"pnpm {pinned_version} is not usable from PATH and npm is unavailable to install it")
    tools_root = workdir.parent / "pnpm-tools"
    tools_root.mkdir(parents=True, exist_ok=True)
    completed = _run_command(
        [npm, "install", "--prefix", str(tools_root), "--no-save", "--no-audit", "--no-fund", f"pnpm@{pinned_version}"],
        cwd=workdir,
        env=base_env,
        timeout_seconds=min(timeout_seconds, INSTALL_TIMEOUT_SECONDS),
    )
    if completed.returncode != 0:
        raise StackProofError(f"npm could not install pnpm@{pinned_version}: {_normalised_output(completed.stderr)}")
    bin_dir = tools_root / "node_modules" / ".bin"
    env = dict(base_env)
    env["PATH"] = f"{bin_dir}{os.pathsep}{base_env.get('PATH', '')}"
    probe = _run_command(["pnpm", _VERSION_FLAG], cwd=workdir, env=env, timeout_seconds=smaller_timeout)
    if probe.returncode != 0 or _normalised_output(probe.stdout).splitlines()[-1:] != [pinned_version]:
        raise StackProofError(f"bootstrapped pnpm did not report the pinned version {pinned_version}")
    return env, _observed("toolchain.pnpm.resolution", f"pnpm {pinned_version} installed into the isolated proof workspace with npm")


def _read_package_version(workdir: Path, package: str) -> str:
    package_json = workdir / "node_modules" / package / _PACKAGE_JSON
    try:
        parsed = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StackProofError(f"installed package {package!r} has no readable package.json: {exc}") from exc
    version = parsed.get("version") if isinstance(parsed, dict) else None
    if not isinstance(version, str) or not version:
        raise StackProofError(f"installed package {package!r} does not declare a version")
    return version


def _check(check_id: str, observations: Sequence[ProvenanceRecord], *, passed: bool = True) -> dict[str, Any]:
    return {
        "id": check_id,
        "status": "passed" if passed else "failed",
        "observations": [_record_dict(record) for record in observations],
    }


def _command_observations(role: CommandRole, exit_code: int, stdout: str, stderr: str, workdir: Path) -> tuple[ProvenanceRecord, ...]:
    observations: list[ProvenanceRecord] = [_observed(f"command.{role.value}.exit_code", exit_code)]
    if role == CommandRole.TOOLCHAIN:
        installed = [package for package in _INSTALLED_PACKAGES if (workdir / "node_modules" / package / _PACKAGE_JSON).is_file()]
        if installed != list(_INSTALLED_PACKAGES):
            raise StackProofError(f"pnpm install did not install {', '.join(_INSTALLED_PACKAGES)}: found {installed}")
        observations.append(_observed("command.toolchain.installed_packages", ", ".join(installed)))
    elif role == CommandRole.TEST:
        summary = _summary_lines(stdout, [re.compile(r"^Test Files\s+1 passed \(1\)$"), re.compile(r"^Tests\s+1 passed \(1\)$")])
        if len(summary) != 2:
            raise StackProofError(f"vitest output did not record one passing test file and one passing test: {stdout or stderr}")
        observations.append(_observed("command.test.output", " | ".join(summary)))
    else:
        output = stdout or stderr
        observations.append(_observed("command.lint.output", output or "(no output)"))
    return tuple(observations)


def _shared_reference_stack_observations(manifest: VersionManifest) -> tuple[ProvenanceRecord, ...]:
    try:
        installation = install_reference_stack(manifest)
    except Exception as exc:
        raise StackProofError(f"shared reference-stack conformance kit failed: {exc}") from exc
    observations = [
        _derived(
            f"conformance.reference_stack.{binding.port}",
            binding.conformance_proof,
            "farna.reference_stack.install_reference_stack",
        )
        for binding in installation.bindings
    ]
    if not all(binding.claimable_as_supported for binding in installation.bindings):
        raise StackProofError("shared reference-stack conformance kit did not pass for every closed port binding")
    return tuple(observations)


def _require_proof_targets(manifest: VersionManifest) -> StackTuple:
    """Resolve the declared stack tuple and proof cell required by the proof script."""
    stack = next((candidate for candidate in manifest.supported_stacks if candidate.id == TYPESCRIPT_PNPM_VITEST_STACK_ID), None)
    if stack is None:
        raise StackProofError(f"manifest does not declare the {TYPESCRIPT_PNPM_VITEST_STACK_ID} stack tuple")
    proof_cell = next((cell for cell in manifest.proof_cells if cell.id == PROOF_CELL_ID), None)
    if proof_cell is None or proof_cell.stack != stack.id:
        raise StackProofError(f"manifest does not declare the {PROOF_CELL_ID} proof cell for {stack.id}")
    return stack


def _run_probe_commands(
    probe: RepositoryProbeResult,
    workdir: Path,
    *,
    env: Mapping[str, str],
    timeout_seconds: int,
) -> tuple[list[dict[str, Any]], dict[str, tuple[ProvenanceRecord, ...]]]:
    """Execute every probe-discovered command in the isolated proof workspace."""
    probe_by_role = {command.role: command for command in probe.commands}
    command_receipts: list[dict[str, Any]] = []
    command_observations: dict[str, tuple[ProvenanceRecord, ...]] = {}
    for role_value in (CommandRole.TOOLCHAIN.value, CommandRole.TEST.value, CommandRole.LINT.value):
        role = CommandRole(role_value)
        discovered = probe_by_role.get(role)
        if discovered is None:
            raise StackProofError(f"repository probe did not discover the {role_value} command")
        expected = EXPECTED_COMMANDS[role_value]
        if discovered.command != expected:
            raise StackProofError(f"repository probe discovered {discovered.command!r} for {role_value}; expected {expected!r}")
        argv = shlex.split(discovered.command)
        completed = _run_command(argv, cwd=workdir, env=env, timeout_seconds=timeout_seconds)
        if completed.returncode != 0:
            raise StackProofError(
                f"probe command {discovered.command!r} exited {completed.returncode}: {_normalised_output(completed.stderr) or _normalised_output(completed.stdout)}",
            )
        stdout = _normalised_output(completed.stdout)
        stderr = _normalised_output(completed.stderr)
        observations = _command_observations(role, completed.returncode, stdout, stderr, workdir)
        command_observations[role_value] = observations
        command_receipts.append(
            {
                "role": role_value,
                "command": discovered.command,
                "exit_code": completed.returncode,
                "provenance": [_record_dict(discovered.provenance)],
                "observations": [_record_dict(record) for record in observations],
            },
        )
    return command_receipts, command_observations


def run_typescript_stack_proof(
    fixture_root: Path = FIXTURE_ROOT,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute the TypeScript supported-stack proof and return its receipt."""
    manifest = load_manifest()
    stack = _require_proof_targets(manifest)
    probe = probe_repository_path(TYPESCRIPT_PNPM_VITEST_STACK_ID, fixture_root)
    if probe.outcome is not ProbeOutcome.PASS:
        raise StackProofError(f"repository probe declined the fixture: {probe.reason_code} - {probe.reason}")
    pins = fixture_pin_versions(fixture_root)
    if pins != {key: stack.versions.get(key) for key in pins}:
        raise StackProofError(f"fixture pins {pins} do not match the manifest tuple versions {stack.versions}")

    fixture_digest = fixture_tree_digest(fixture_root)
    with tempfile.TemporaryDirectory(prefix="farna-typescript-stack-proof-") as temporary:
        workdir = Path(temporary) / "fixture"
        shutil.copytree(fixture_root, workdir, ignore=shutil.ignore_patterns("node_modules"))
        env, pnpm_resolution = _resolve_pnpm(workdir, pins["toolchain"], timeout_seconds)
        command_receipts, command_observations = _run_probe_commands(
            probe,
            workdir,
            env=env,
            timeout_seconds=timeout_seconds,
        )
        node_version = _version_output(["node", _VERSION_FLAG], cwd=workdir, env=env, timeout_seconds=min(timeout_seconds, SMALL_TIMEOUT_SECONDS), label="node")
        node_major = _parse_node_major(node_version)
        pnpm_version = _version_output(["pnpm", _VERSION_FLAG], cwd=workdir, env=env, timeout_seconds=min(timeout_seconds, SMALL_TIMEOUT_SECONDS), label="pnpm")
        installed_versions = {package: _read_package_version(workdir, package) for package in _INSTALLED_PACKAGES}
        typecheck = _run_command(["pnpm", "exec", "tsc6", "--noEmit"], cwd=workdir, env=env, timeout_seconds=timeout_seconds)
        typecheck_output = _normalised_output(typecheck.stderr) or _normalised_output(typecheck.stdout)

    expected_node_major = support_window_node_major(stack.support_window or "")
    conformance_checks = [
        _check(
            "tuple_versions_match_fixture_pins",
            [_observed(f"fixture.pin.{key}", pins[key]) for key in ("language", "toolchain", "package_manager", "test", "lint")],
        ),
        _check(
            "repository_probe_passes_with_derived_commands",
            [
                _observed("probe.outcome", probe.outcome.value),
                _observed("probe.stack_id", probe.stack_id),
                _observed("probe.commands", " | ".join(f"{command.role.value}: {command.command}" for command in probe.commands)),
            ],
        ),
        _check("toolchain_command_exit_zero", command_observations[CommandRole.TOOLCHAIN.value]),
        _check("test_command_exit_zero", command_observations[CommandRole.TEST.value]),
        _check("lint_command_exit_zero", command_observations[CommandRole.LINT.value]),
        _check(
            "installed_tool_versions_match_tuple_pins",
            [
                _observed("installed.typescript", installed_versions["typescript"]),
                _observed("installed.vitest", installed_versions["vitest"]),
                _observed("installed.eslint", installed_versions["eslint"]),
                _observed("installed.pnpm", pnpm_version),
            ],
            passed=(
                installed_versions["typescript"] == stack.versions["language"] and installed_versions["vitest"] == stack.versions["test"] and installed_versions["eslint"] == stack.versions["lint"] and pnpm_version == stack.versions["toolchain"] and pnpm_version == stack.versions["package_manager"]
            ),
        ),
        _check(
            "node_runtime_matches_support_window",
            [_observed("environment.node_major", node_major)],
            passed=node_major == expected_node_major,
        ),
        _check(
            "typescript_compiler_typecheck_exit_zero",
            [
                _observed("command.typecheck.command", "pnpm exec tsc6 --noEmit"),
                _observed("command.typecheck.exit_code", typecheck.returncode),
                _observed("command.typecheck.output", typecheck_output or "(no output)"),
            ],
            passed=typecheck.returncode == 0,
        ),
        _check("shared_reference_stack_conformance_kit_passed", _shared_reference_stack_observations(manifest)),
    ]
    failed = [check["id"] for check in conformance_checks if check["status"] != "passed"]
    if failed:
        raise StackProofError(f"conformance check(s) failed: {', '.join(failed)}")

    receipt: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "proof_cell": PROOF_CELL_ID,
        "kind": PROOF_CELL_KIND,
        "stack": {
            "id": stack.id,
            "name": stack.name,
            "milestone": stack.milestone,
            "versions": {key: stack.versions.get(key) for key in ("language", "toolchain", "package_manager", "test", "lint")},
            "support_window": stack.support_window,
        },
        "fixture": {"path": FIXTURE_RELATIVE_PATH, "tree_sha256": fixture_digest},
        "repository_probe": probe.model_dump(mode="json", exclude_none=True),
        "environment": {
            "node_version": node_version,
            "node_major": node_major,
            "pnpm_version": pnpm_version,
            "pnpm_resolution": pnpm_resolution.value,
        },
        "installed_versions": {**installed_versions, "pnpm": pnpm_version},
        "commands": command_receipts,
        "conformance": {"checks": conformance_checks, "passed": True},
        "unclaimed": [_record_dict(_unavailable(field, reason)) for field, reason in UNCLAIMED_FIELDS],
        "passed": True,
    }
    receipt["receipt_digest"] = canonical_digest(receipt)
    return receipt


def _parse_node_major(node_version: str) -> int:
    match = re.fullmatch(r"v?(\d+)\.\d+\.\d+", node_version.strip())
    if match is None:
        raise StackProofError(f"node reported an unparseable version {node_version!r}")
    return int(match.group(1))


def _validate_records(records: Any, *, allowed: set[ProvenanceClass]) -> list[ProvenanceRecord]:
    if not isinstance(records, list) or not records:
        raise StackProofError("expected a non-empty list of provenance records")
    parsed: list[ProvenanceRecord] = []
    for raw in records:
        record = ProvenanceRecord.model_validate(raw)
        if record.provenance_class not in allowed:
            raise StackProofError(f"record {record.field!r} has unexpected provenance class {record.provenance_class.value}")
        parsed.append(record)
    return parsed


def _verify_command_entry(
    entry: Any,
    probe_commands: Mapping[str, Any],
    seen_roles: list[str],
) -> list[str]:
    """Validate one receipt command entry and return its problems."""
    if not isinstance(entry, dict):
        return ["receipt command entry is not an object"]
    problems: list[str] = []
    role = entry.get("role")
    seen_roles.append(str(role))
    discovered = probe_commands.get(str(role))
    if discovered is None:
        return [f"receipt command role {role!r} is not a probe-discovered role"]
    if entry.get("command") != discovered.command:
        problems.append(f"receipt command for {role!r} does not match the probe-discovered command {discovered.command!r}")
    if entry.get("exit_code") != 0:
        problems.append(f"receipt command for {role!r} did not exit 0 (recorded {entry.get('exit_code')!r})")
    try:
        provenance = _validate_records(entry.get("provenance"), allowed={ProvenanceClass.DERIVED})
        observations = _validate_records(entry.get("observations"), allowed={ProvenanceClass.OBSERVED})
    except StackProofError as exc:
        problems.append(f"receipt command provenance for {role!r} is invalid: {exc}")
        return problems
    if len(provenance) != 1:
        problems.append(f"receipt command for {role!r} must carry exactly one derived provenance record")
    elif provenance[0].method != TYPESCRIPT_PNPM_VITEST_PROBE_METHOD or provenance[0].value != discovered.command:
        problems.append(f"receipt command provenance for {role!r} does not match the probe method and command")
    if not any(record.field == f"command.{role}.exit_code" and record.value == 0 for record in observations):
        problems.append(f"receipt command for {role!r} has no observed exit-code record of 0")
    return problems


def _verify_commands(receipt: Mapping[str, Any], probe: RepositoryProbeResult) -> list[str]:
    problems: list[str] = []
    commands = receipt.get("commands")
    if not isinstance(commands, list):
        return ["receipt has no commands list"]
    probe_commands = {command.role.value: command for command in probe.commands}
    seen_roles: list[str] = []
    for entry in commands:
        problems.extend(_verify_command_entry(entry, probe_commands, seen_roles))
    if sorted(seen_roles) != sorted(probe_commands):
        problems.append(f"receipt command roles {seen_roles} do not match probe roles {sorted(probe_commands)}")
    return problems


def _verify_conformance(receipt: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    conformance = receipt.get("conformance")
    if not isinstance(conformance, dict) or conformance.get("passed") is not True:
        return ["receipt conformance block is missing or not marked passed"]
    checks = conformance.get("checks")
    if not isinstance(checks, list):
        return ["receipt conformance checks are missing"]
    ids = [check.get("id") for check in checks if isinstance(check, dict)]
    if tuple(ids) != CONFORMANCE_CHECK_IDS:
        problems.append(f"receipt conformance check ids {ids} do not match the required checks")
    for check in checks:
        if not isinstance(check, dict):
            problems.append("receipt conformance check is not an object")
            continue
        if check.get("status") != "passed":
            problems.append(f"receipt conformance check {check.get('id')!r} is not passed")
        try:
            _validate_records(check.get("observations"), allowed={ProvenanceClass.OBSERVED, ProvenanceClass.DERIVED})
        except StackProofError as exc:
            problems.append(f"conformance check {check.get('id')!r} observations are invalid: {exc}")
    return problems


def _verify_identity_fields(receipt: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    if receipt.get("schema") != RECEIPT_SCHEMA:
        problems.append(f"receipt schema is {receipt.get('schema')!r}, expected {RECEIPT_SCHEMA!r}")
    if receipt.get("proof_cell") != PROOF_CELL_ID:
        problems.append(f"receipt proof_cell is {receipt.get('proof_cell')!r}, expected {PROOF_CELL_ID!r}")
    if receipt.get("kind") != PROOF_CELL_KIND:
        problems.append(f"receipt kind is {receipt.get('kind')!r}, expected {PROOF_CELL_KIND!r}")
    if receipt.get("passed") is not True:
        problems.append("receipt is not marked passed")
    return problems


def _resolve_manifest_stack(manifest: VersionManifest) -> tuple[StackTuple | None, list[str]]:
    stack = next((candidate for candidate in manifest.supported_stacks if candidate.id == TYPESCRIPT_PNPM_VITEST_STACK_ID), None)
    if stack is None:
        return None, ["manifest does not declare the typescript-pnpm-vitest stack tuple"]
    return stack, []


def _verify_stack_block(receipt: Mapping[str, Any], stack: StackTuple, expected_versions: dict[str, Any]) -> list[str]:
    receipt_stack = receipt.get("stack")
    if not isinstance(receipt_stack, dict):
        return ["receipt stack block is missing"]
    problems: list[str] = []
    if receipt_stack.get("id") != stack.id or receipt_stack.get("name") != stack.name:
        problems.append("receipt stack identity does not match the manifest tuple")
    if receipt_stack.get("versions") != expected_versions:
        problems.append(f"receipt stack versions {receipt_stack.get('versions')!r} do not match the manifest tuple {expected_versions!r}")
    if receipt_stack.get("support_window") != stack.support_window:
        problems.append("receipt support window does not match the manifest tuple")
    return problems


def _verify_fixture_block(receipt: Mapping[str, Any], fixture_root: Path) -> list[str]:
    fixture_block = receipt.get("fixture")
    if not isinstance(fixture_block, dict) or fixture_block.get("path") != FIXTURE_RELATIVE_PATH:
        return [f"receipt fixture path is not {FIXTURE_RELATIVE_PATH!r}"]
    try:
        digest = fixture_tree_digest(fixture_root)
    except StackProofError as exc:
        return [str(exc)]
    if fixture_block.get("tree_sha256") != digest:
        return [f"receipt fixture digest does not match the committed fixture ({digest})"]
    return []


def _verify_digest(receipt: Mapping[str, Any], proof_cell: ProofCell | None) -> list[str]:
    stored_digest = receipt.get("receipt_digest")
    expected_digest = canonical_digest(receipt_body(receipt))
    problems: list[str] = []
    if stored_digest != expected_digest:
        problems.append(f"receipt digest {stored_digest!r} does not match the canonical receipt body ({expected_digest})")
    if proof_cell is not None and proof_cell.evidence and isinstance(stored_digest, str) and stored_digest not in proof_cell.evidence:
        problems.append("manifest proof cell evidence does not record the receipt digest")
    return problems


def _verify_probe_block(receipt: Mapping[str, Any], fixture_root: Path) -> list[str]:
    probe = probe_repository_path(TYPESCRIPT_PNPM_VITEST_STACK_ID, fixture_root)
    if probe.outcome is not ProbeOutcome.PASS:
        return [f"repository probe declined the fixture: {probe.reason_code} - {probe.reason}"]
    problems: list[str] = []
    recorded_probe = receipt.get("repository_probe")
    if recorded_probe != probe.model_dump(mode="json", exclude_none=True):
        problems.append("receipt repository probe block does not match a fresh probe of the committed fixture")
    problems.extend(_verify_commands(receipt, probe))
    return problems


def _verify_pins(fixture_root: Path, expected_versions: dict[str, Any]) -> list[str]:
    try:
        pins = fixture_pin_versions(fixture_root)
    except StackProofError as exc:
        return [str(exc)]
    if pins != expected_versions:
        return [f"fixture pins {pins} do not match the manifest tuple {expected_versions}"]
    return []


def _verify_installed_versions(receipt: Mapping[str, Any], expected_versions: dict[str, Any]) -> list[str]:
    installed = receipt.get("installed_versions")
    if not isinstance(installed, dict):
        return ["receipt installed_versions block is missing"]
    problems: list[str] = []
    expected_fields = (
        ("typescript", "language", "installed TypeScript version does not match the tuple language version"),
        ("vitest", "test", "installed vitest version does not match the tuple test version"),
        ("eslint", "lint", "installed eslint version does not match the tuple lint version"),
        ("pnpm", "toolchain", "installed pnpm version does not match the tuple toolchain version"),
    )
    for installed_key, version_key, message in expected_fields:
        if installed.get(installed_key) != expected_versions[version_key]:
            problems.append(message)
    return problems


def _verify_environment_block(receipt: Mapping[str, Any], stack: StackTuple) -> list[str]:
    environment = receipt.get("environment")
    if not isinstance(environment, dict):
        return ["receipt environment block is missing"]
    problems: list[str] = []
    support_window = stack.support_window or ""
    try:
        expected_major = support_window_node_major(support_window)
    except StackProofError as exc:
        problems.append(str(exc))
    else:
        if environment.get("node_major") != expected_major:
            problems.append(f"receipt Node major {environment.get('node_major')!r} does not match the tuple support window Node {expected_major}")
    return problems


def _verify_unclaimed(receipt: Mapping[str, Any]) -> list[str]:
    unclaimed = receipt.get("unclaimed")
    try:
        unclaimed_records = _validate_records(unclaimed, allowed={ProvenanceClass.UNAVAILABLE})
    except StackProofError as exc:
        return [f"receipt unclaimed provenance is invalid: {exc}"]
    fields = [record.field for record in unclaimed_records]
    if fields != [field for field, _ in UNCLAIMED_FIELDS]:
        return [f"receipt unclaimed fields {fields} do not match the expected unclaimed items"]
    return []


def verify_receipt(receipt: Mapping[str, Any], manifest: VersionManifest, fixture_root: Path = FIXTURE_ROOT) -> list[str]:
    """Verify a committed proof receipt against the manifest, fixture and probe; return problems."""
    stack, stack_problems = _resolve_manifest_stack(manifest)
    if stack is None:
        return stack_problems
    problems = _verify_identity_fields(receipt)

    proof_cell = next((cell for cell in manifest.proof_cells if cell.id == PROOF_CELL_ID), None)
    if proof_cell is None or proof_cell.stack != stack.id or proof_cell.status != "passed":
        problems.append(f"manifest proof cell {PROOF_CELL_ID!r} is not a passed proof cell for {stack.id!r}")
    elif not proof_cell.evidence or RECEIPT_RELATIVE_PATH not in proof_cell.evidence:
        problems.append(f"manifest proof cell evidence does not name the receipt path {RECEIPT_RELATIVE_PATH}")

    expected_versions = {key: stack.versions.get(key) for key in ("language", "toolchain", "package_manager", "test", "lint")}
    problems.extend(_verify_stack_block(receipt, stack, expected_versions))
    problems.extend(_verify_fixture_block(receipt, fixture_root))
    problems.extend(_verify_digest(receipt, proof_cell))
    problems.extend(_verify_probe_block(receipt, fixture_root))
    problems.extend(_verify_pins(fixture_root, expected_versions))
    problems.extend(_verify_installed_versions(receipt, expected_versions))
    problems.extend(_verify_environment_block(receipt, stack))
    problems.extend(_verify_conformance(receipt))
    problems.extend(_verify_unclaimed(receipt))
    return problems


def _probe_tool_version(argv: Sequence[str], *, timeout_seconds: int = 10) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Execute a resolved tool version probe; return ``(completed, None)`` or ``(None, failure)``."""
    try:
        command = _process_command(resolve_tool_command(argv))
    except StackProofError as exc:
        return None, f"could not be prepared for execution: {exc}"
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"could not be executed: {exc}"
    if completed.returncode != 0:
        return None, f"failed with exit code {completed.returncode}"
    return completed, None


def _pnpm_probe_failure(pnpm: str, pinned_pnpm: str) -> str | None:
    """Return why the resolved pnpm is unusable, or None when it matches the pin."""
    probed, failure = _probe_tool_version([pnpm, _VERSION_FLAG])
    if probed is None:
        return f"pnpm --version {failure}"
    reported_lines = _normalised_output(probed.stdout).splitlines()
    reported = reported_lines[-1] if reported_lines else ""
    if reported == pinned_pnpm:
        return None
    return f"pnpm --version reported {reported!r}, expected pinned {pinned_pnpm!r}"


def _npm_probe_failure(npm: str) -> str | None:
    """Return why the resolved npm is unusable, or None when it launches."""
    probed, failure = _probe_tool_version([npm, _VERSION_FLAG])
    if probed is not None:
        return None
    return f"npm --version {failure}"


def _package_manager_unavailable_reason(pinned_pnpm: str) -> str | None:
    """Return why no usable package manager is reachable for the pinned pnpm, or None when one is."""
    pnpm = shutil.which("pnpm")
    npm = shutil.which("npm")
    if pnpm is None and npm is None:
        return "neither pnpm nor npm is on PATH"
    failures: list[str] = []
    if pnpm is not None:
        pnpm_failure = _pnpm_probe_failure(pnpm, pinned_pnpm)
        if pnpm_failure is None:
            return None
        failures.append(pnpm_failure)
    if npm is not None:
        npm_failure = _npm_probe_failure(npm)
        if npm_failure is None:
            return None
        failures.append(npm_failure)
    return "; ".join(failures)


def live_toolchain_unavailable_reason() -> str | None:
    """Return why the pinned live toolchain is unavailable on this host, or None when it is.

    Availability is established by actually launching each resolved tool through
    the platform-safe wrapper (``resolve_tool_command``/``_process_command``),
    not merely by ``shutil.which``: on Windows a PATH resolve to ``pnpm.CMD`` is
    unlaunchable without the command interpreter, and the guard must report that
    instead of letting the proof fail. The pinned pnpm version (or an npm
    fallback able to install it) must also be reachable, mirroring
    ``_resolve_pnpm``.
    """
    node = shutil.which("node")
    if node is None:
        return "node is not on PATH"
    completed, node_failure = _probe_tool_version([node, _VERSION_FLAG])
    if completed is None:
        return f"node --version {node_failure}"
    try:
        manifest = load_manifest()
    except Exception:
        return "version manifest could not be loaded"
    stack = next((candidate for candidate in manifest.supported_stacks if candidate.id == TYPESCRIPT_PNPM_VITEST_STACK_ID), None)
    if stack is None or not stack.support_window:
        return "typescript-pnpm-vitest tuple is not declared"
    pinned_pnpm = stack.versions.get("toolchain")
    if not isinstance(pinned_pnpm, str) or not pinned_pnpm:
        return "typescript-pnpm-vitest tuple does not pin a pnpm toolchain version"
    try:
        expected_major = support_window_node_major(stack.support_window)
    except StackProofError as exc:
        return str(exc)
    try:
        actual_major = _parse_node_major(completed.stdout)
    except StackProofError as exc:
        return str(exc)
    if actual_major != expected_major:
        return f"the proof requires Node {expected_major}; this host has Node {actual_major}"
    return _package_manager_unavailable_reason(pinned_pnpm)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute or verify the TypeScript supported-stack proof receipt.")
    parser.add_argument("--fixture", default=str(FIXTURE_ROOT))
    parser.add_argument("--receipt", default=str(RECEIPT_PATH))
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="execute the proof and write the receipt")
    mode.add_argument("--verify", action="store_true", help="verify the committed receipt without executing the toolchain")
    args = parser.parse_args(argv)
    fixture_root = Path(args.fixture)
    receipt_path = Path(args.receipt)
    if args.verify:
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707: receipt_path is the operator-selected --receipt CLI path in a local proof script, not untrusted input
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"FAILED: could not read receipt {receipt_path}: {exc}\n")
            return 1
        problems = verify_receipt(receipt, load_manifest(), fixture_root)
        if problems:
            sys.stderr.write("FAILED: receipt verification problems:\n" + "\n".join(f"- {problem}" for problem in problems) + "\n")
            return 1
        sys.stdout.write(f"verified {receipt_path} ({receipt['receipt_digest']})\n")
        return 0
    try:
        receipt = run_typescript_stack_proof(fixture_root, timeout_seconds=args.timeout_seconds)
    except StackProofError as exc:
        sys.stderr.write(f"FAILED: {exc}\n")
        return 1
    if args.write:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")  # NOSONAR pythonsecurity:S8707: receipt_path is the operator-selected --receipt CLI path in a local proof script, not untrusted input
        sys.stdout.write(f"wrote {receipt_path} ({receipt['receipt_digest']})\n")
        return 0
    sys.stdout.write(json.dumps(receipt, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
