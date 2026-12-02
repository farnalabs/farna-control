#!/usr/bin/env python3
"""Post-release verification of the published Bundled Runner air-gap image (FAR-1770).

The release pipeline publishes ``ghcr.io/farnalabs/farna-control/runner-opencode``
at the RC tag. Publishing the bytes is not the same as proving them, and the
``v0.3.332-rc1`` release demonstrated the gap: its image declared
``ENTRYPOINT ["/usr/bin/tini", "--", "sleep", "infinity"]``, the provider also
sets ``Cmd=["sleep", "infinity"]``, so Docker appended the two and every
workspace container exited 1 with ``sleep: invalid time interval 'sleep'``.
Nothing in the release pipeline noticed - the smoke check only ran
``opencode --version`` with an overridden entrypoint.

This script is the runnable check that closes that hole. It resolves the
published digest, asserts the image contract the runtime provider depends on,
asserts the image bakes none of the LLM-mode rig's test-only artefacts, and
(unless ``--contract-only``) runs the merged deny-all-egress acceptance rigs
against the digest-pinned image:

    python scripts/verify_air_gap_runner_release.py --tag v0.3.332-rc2
    python scripts/verify_air_gap_runner_release.py \\
        --tag v0.3.332-rc2 --digest sha256:<64 hex>
    python scripts/verify_air_gap_runner_release.py --tag <tag> --contract-only

The image contract is exactly:

* ``Entrypoint == ["/usr/bin/tini", "--"]`` (no ``sleep`` argument - the defect
  that shipped in ``v0.3.332-rc1``);
* ``Cmd == ["sleep", "infinity"]``.

Every step that fails is reported with the value it observed, and the process
exits non-zero: a failed verification can never look like a pass. That includes
the acceptance leg: it must pass exactly :data:`ACCEPTANCE_EXPECTED_TESTS`
docker-marked tests, verified from a JUnit report rather than from pytest's exit
code, because ``-q`` still exits 0 when a test is renamed, removed, xfailed or
deselected.

The acceptance leg runs two rigs in one pytest invocation: the script-mode rig
(``test_air_gap_acceptance.py``) and the LLM-mode rig
(``test_air_gap_llm_mode.py``, which proves a real model turn against a loopback
stub under deny-all). The image-content check is a separate bounded ``docker run``
probe that fails if the image bakes any of the LLM-mode rig's test-only artefacts
(a stub server, an OpenCode config, or an observer script) - design section 7.

A JSON evidence record (default ``air-gap-runner-verification.json``) is written
on success *and* on failure, and a Markdown summary is printed to stdout. The
record is the artifact published next to an air-gap claim; a failure blocks the
unqualified claim. The ``--output`` path is operator-supplied and is constrained
to a relative path inside the current directory: an absolute path or a ``..``
component is rejected with a non-zero exit before any verification runs.

The module is import-safe: helpers and :func:`perform_verification` can be
imported and exercised without running the CLI, which is how the unit tests in
``backend/tests/unit/scripts/test_verify_air_gap_runner_release.py`` drive it
with a fake command runner (no Docker required).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # nosec B404 - fixed docker/uv/git argv lists, never a shell string
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

#: The published first-party Bundled Runner image repository.
DEFAULT_IMAGE_REPO = "ghcr.io/farnalabs/farna-control/runner-opencode"

#: Default evidence file, relative to the working directory.
DEFAULT_OUTPUT = "air-gap-runner-verification.json"

#: Evidence record schema identifier, so a consumer can reject an unknown shape.
EVIDENCE_SCHEMA = "farna-control.air-gap-runner-verification/v1"

#: The exact entrypoint the runtime provider contracts for. tini is PID 1 so
#: signal handling is correct, and nothing else may live there: the provider
#: supplies the keep-alive through Cmd.
REQUIRED_ENTRYPOINT: tuple[str, ...] = ("/usr/bin/tini", "--")

#: The exact CMD the provider also passes at container-create time. Keeping the
#: keep-alive in CMD (and only in CMD) is what stops Docker from appending it
#: twice.
REQUIRED_CMD: tuple[str, ...] = ("sleep", "infinity")

#: Opt-in flag the acceptance rig requires at collection.
ACCEPTANCE_FLAG = "FARNA_CONTROL_AIR_GAP_ACCEPTANCE"

#: Digest-pinned image reference variable the acceptance rig reads.
ACCEPTANCE_IMAGE_ENV = "FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE"

#: The merged acceptance rigs, relative to ``backend/``. The script-mode rig
#: proves a live ``sandbox_agent`` under deny-all; the LLM-mode rig proves a real
#: model turn on the same path under deny-all. Both run in one pytest invocation.
ACCEPTANCE_TESTS: tuple[str, ...] = (
    "tests/docker/test_air_gap_acceptance.py",
    "tests/docker/test_air_gap_llm_mode.py",
)

#: The two rigs' six tests (five script-mode, one LLM-mode). The acceptance run
#: writes a JUnit report and the pass count is asserted against this, because
#: ``pytest -m docker -q`` still exits 0 when a test is renamed, removed, xfailed
#: or deselected - so without the count a partial collection would be reported as
#: a clean pass.
ACCEPTANCE_EXPECTED_TESTS = 6

#: Wall-clock ceiling for the acceptance subprocess. The rig's own per-test
#: ``--timeout`` is 900s; this is the outer bound for the whole module.
ACCEPTANCE_TIMEOUT_SECONDS = 3600

#: Wall-clock ceiling for the image-content probe. It runs ``/bin/sh`` against
#: the image's own filesystem, so it is quick; the bound only guards a hung
#: container start.
IMAGE_CONTENT_TIMEOUT_SECONDS = 120

#: Test-only artefacts the LLM-mode rig injects into the workspace at run time
#: (``backend/tests/docker/test_air_gap_llm_mode.py``): the loopback stub server,
#: the injected OpenCode config, and the observer script. Design section 7
#: requires the production image to bake none of them, so an accidental bake is
#: caught here rather than trusted to review.
FORBIDDEN_IMAGE_PATHS: tuple[str, ...] = (
    "/home/user/stub/server.js",
    "/home/user/.config/opencode/opencode.json",
    "/home/user/observe.js",
)

#: A digest pin: ``sha256:`` plus 64 lowercase hex characters.
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

#: Repository root (``scripts/``'s parent), resolved at import time.
_REPO_ROOT = Path(__file__).resolve().parents[1]


class VerificationError(RuntimeError):
    """A verification step failed; the message always names the observed value."""


@dataclass(frozen=True)
class CommandResult:
    """Captured result of one external command."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


#: A command runner: ``(argv, env=..., cwd=..., timeout=..., capture=...)``.
CommandRunner = Callable[..., CommandResult]


@dataclass(frozen=True)
class VerificationResult:
    """The evidence record plus the failures that made it not OK."""

    evidence: dict[str, Any]
    failures: list[str]

    @property
    def ok(self) -> bool:
        """Whether every step passed."""
        return not self.failures


# --------------------------------------------------------------------------- #
# Command construction (shared with the unit tests so argv cannot drift)
# --------------------------------------------------------------------------- #
def manifest_digest_command(image_repo: str, tag: str) -> list[str]:
    """The ``docker buildx imagetools inspect`` call that resolves a tag's digest."""
    return [
        "docker",
        "buildx",
        "imagetools",
        "inspect",
        f"{image_repo}:{tag}",
        "--format",
        "{{json .Manifest.Digest}}",
    ]


def image_present_command(image_ref: str) -> list[str]:
    """The cheap local-presence probe, so a locally built image is not re-pulled."""
    return ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref]


def image_pull_command(image_ref: str) -> list[str]:
    """The pull used only when the digest reference is absent locally."""
    return ["docker", "pull", image_ref]


def image_config_command(image_ref: str) -> list[str]:
    """The config inspection that supplies the observed ENTRYPOINT/CMD."""
    return ["docker", "image", "inspect", "--format", "{{json .Config}}", image_ref]


def image_content_command(image_ref: str) -> list[str]:
    """A bounded in-image probe asserting the test-only artefacts are absent.

    Runs ``/bin/sh`` under deny-all egress against the image's own filesystem
    (the workspace ``$HOME`` tmpfs is a runtime mount, so it is not present
    here), which is what makes it observe what the image bakes rather than what
    a run injects. The loop exits non-zero and names the offending path if any
    test-only artefact was baked in; it prints ``ABSENT`` and exits 0 otherwise.
    """
    checks = " ".join(f"if [ -e {path} ]; then echo 'PRESENT {path}'; exit 1; fi;" for path in FORBIDDEN_IMAGE_PATHS)
    script = f"set -e; {checks} echo ABSENT"
    return [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--entrypoint",
        "/bin/sh",
        image_ref,
        "-c",
        script,
    ]


def git_commit_command() -> list[str]:
    """The repository commit recorded in the evidence."""
    return ["git", "rev-parse", "HEAD"]


def build_acceptance_command(junit_xml: Path | None = None) -> list[str]:
    """The exact acceptance invocation (run from ``backend/``).

    Both rigs run in one pytest invocation so a single JUnit report and a single
    pass count cover them. ``junit_xml`` appends ``--junitxml=<path>`` so the
    caller can assert the number of tests that actually passed: ``-q`` still
    exits 0 for a partial collection (a renamed, removed, xfailed or deselected
    test), so the exit code alone cannot certify the full six-test pass.
    """
    command = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        *ACCEPTANCE_TESTS,
        "-m",
        "docker",
        "-q",
        "--tb=short",
        "--timeout=900",
        # Defence in depth for the gated-suite warning gate installed by
        # tests/conftest.py::pytest_runtest_setup. Byte-identical to every CI
        # command; pinned by
        # tests/architecture/test_ci_pytest_commands_carry_the_warning_gate.py.
        "-W",
        "error::pytest.PytestUnraisableExceptionWarning",
        "--disable-warnings",
    ]
    if junit_xml is not None:
        command.append(f"--junitxml={junit_xml.as_posix()}")
    return command


def parse_junit_summary(path: Path) -> dict[str, int] | None:
    """Count passed/failed/error/skipped tests from a pytest JUnit XML report.

    Returns ``None`` when the report is missing or unreadable, so the caller
    fails loudly instead of silently accepting an unverifiable run. The
    resulting ``passed`` count is what :func:`_run_acceptance` checks against
    :data:`ACCEPTANCE_EXPECTED_TESTS`.
    """
    if not path.is_file():
        return None
    try:
        # S314: pytest-generated local JUnit report, never untrusted input.
        root = ET.parse(str(path)).getroot()  # noqa: S314
    except (OSError, ET.ParseError):
        return None
    testcases = root.findall(".//testcase")
    total = len(testcases)
    failed = sum(1 for case in testcases if case.find("failure") is not None)
    errors = sum(1 for case in testcases if case.find("error") is not None)
    skipped = sum(1 for case in testcases if case.find("skipped") is not None)
    return {
        "total": total,
        "passed": total - failed - errors - skipped,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
    }


def build_acceptance_env(image_ref: str, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The acceptance environment: opt in, and pin the image to this digest.

    ``base_env`` defaults to the current process environment. It is a parameter
    so a test can assert the two overrides without inheriting the machine.
    """
    environment = dict(os.environ if base_env is None else base_env)
    environment[ACCEPTANCE_FLAG] = "1"
    environment[ACCEPTANCE_IMAGE_ENV] = image_ref
    return environment


# --------------------------------------------------------------------------- #
# Parsing and validation
# --------------------------------------------------------------------------- #
def validate_digest(value: str) -> str:
    """Return ``value`` when it is a ``sha256:<64 lowercase hex>`` digest.

    Raises :class:`VerificationError` naming the observed value otherwise, so a
    mutable tag or a truncated digest can never pass as a pin.
    """
    candidate = value.strip()
    if _DIGEST_RE.fullmatch(candidate) is None:
        raise VerificationError(f"invalid image digest {value!r}: expected sha256: followed by 64 lowercase hex characters")
    return candidate


def parse_manifest_digest(output: str) -> str:
    """Parse ``docker buildx imagetools inspect --format '{{json .Manifest.Digest}}'``.

    The template emits a JSON-encoded string (quoted), so the output is decoded
    as JSON rather than stripped of quotes - a malformed body fails loudly
    instead of being coerced into something plausible.
    """
    value = output.strip()
    if not value:
        raise VerificationError("docker buildx imagetools inspect returned no manifest digest")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise VerificationError(f"manifest digest output was not JSON: {value[:400]!r}") from exc
    if not isinstance(parsed, str):
        raise VerificationError(f"manifest digest output was {type(parsed).__name__}, expected a JSON string: {parsed!r}")
    return validate_digest(parsed)


def parse_image_config(output: str) -> dict[str, Any]:
    """Parse ``docker image inspect --format '{{json .Config}}'`` into a mapping."""
    value = output.strip()
    if not value:
        raise VerificationError("docker image inspect returned an empty config")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise VerificationError(f"image config output was not JSON: {value[:400]!r}") from exc
    if not isinstance(parsed, dict):
        raise VerificationError(f"image config output was {type(parsed).__name__}, expected a JSON object")
    return parsed


def _string_list(value: Any) -> list[str] | None:
    """Coerce a Docker JSON string array to ``list[str]``; ``None`` when not an array."""
    if not isinstance(value, list):
        return None
    return [str(item) for item in value]


def observed_contract(config: Mapping[str, Any]) -> dict[str, list[str] | None]:
    """The observed ENTRYPOINT and CMD, exactly as the image declares them."""
    return {
        "entrypoint": _string_list(config.get("Entrypoint")),
        "cmd": _string_list(config.get("Cmd")),
    }


def contract_failures(config: Mapping[str, Any]) -> list[str]:
    """Every way ``config`` violates the runner image contract.

    Returns one message per violated clause, each naming the observed value, so
    a failing run reads as a diagnosis and not as a bare exception. The
    ``v0.3.332-rc1`` defect (a keep-alive ``sleep`` embedded in ENTRYPOINT) gets
    its own message because it is the failure this check exists to prevent.
    """
    failures: list[str] = []
    entrypoint = _string_list(config.get("Entrypoint"))
    cmd = _string_list(config.get("Cmd"))
    if entrypoint is None:
        failures.append(f"image ENTRYPOINT is not a string array (observed {config.get('Entrypoint')!r}); expected {list(REQUIRED_ENTRYPOINT)!r}")
    else:
        if entrypoint != list(REQUIRED_ENTRYPOINT):
            failures.append(f"image ENTRYPOINT mismatch: observed {entrypoint!r}, expected {list(REQUIRED_ENTRYPOINT)!r}")
        sleep_parts = [part for part in entrypoint if "sleep" in part]
        if sleep_parts:
            failures.append(
                f"image ENTRYPOINT embeds a keep-alive 'sleep' argument (observed {entrypoint!r}); "
                "the runtime provider also sets Cmd=['sleep','infinity'], so Docker runs "
                "'sleep infinity sleep infinity' and every workspace container exits 1. "
                "This is the defect that shipped in v0.3.332-rc1: the keep-alive belongs in CMD only."
            )
    if cmd is None:
        failures.append(f"image CMD is not a string array (observed {config.get('Cmd')!r}); expected {list(REQUIRED_CMD)!r}")
    elif cmd != list(REQUIRED_CMD):
        failures.append(f"image CMD mismatch: observed {cmd!r}, expected {list(REQUIRED_CMD)!r}")
    return failures


# --------------------------------------------------------------------------- #
# Process execution
# --------------------------------------------------------------------------- #
def _as_text(value: Any) -> str:
    """Decode a captured stream (``None`` when the command was not captured)."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _tail(text: str, limit: int = 500) -> str:
    """The last ``limit`` characters of ``text``, for a failure message."""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return "..." + stripped[-limit:]


def default_runner(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int | None = None,
    capture: bool = True,
) -> CommandResult:
    """Run ``argv`` without a shell, mapping every failure to a result.

    A timeout and a missing executable become non-zero results rather than
    raised exceptions, so the caller records them in the evidence instead of
    dying with a traceback. ``capture=False`` streams the child's output
    straight to the job log (used for the acceptance rig) and leaves the
    captured streams empty.
    """
    command = [str(part) for part in argv]
    try:
        completed = subprocess.run(  # nosec B603 - fixed argv lists, no shell, no user input
            command,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=capture,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            argv=tuple(command),
            returncode=124,
            stdout=_as_text(exc.stdout),
            stderr=_tail(f"timed out after {timeout}s; {_as_text(exc.stderr)}"),
        )
    except OSError as exc:
        return CommandResult(argv=tuple(command), returncode=127, stdout="", stderr=str(exc))
    return CommandResult(
        argv=tuple(command),
        returncode=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
    )


# --------------------------------------------------------------------------- #
# Verification
# --------------------------------------------------------------------------- #
def _resolve_digest(
    *,
    tag: str | None,
    digest: str | None,
    image_repo: str,
    runner: CommandRunner,
    failures: list[str],
) -> tuple[str | None, str | None, bool]:
    """Resolve the digest to verify, the tag's digest, and whether they conflict.

    A tag is resolved through the registry so the evidence records the exact
    published manifest. When both are supplied they must agree: a tag that has
    been re-pushed to a different digest is a mismatch, never a silent
    preference for one of the two. The third element is ``True`` when a mismatch
    was detected, so the caller short-circuits before touching any image - a
    conflicted run must not pull, inspect or run the acceptance rig.
    """
    tag_digest: str | None = None
    if tag:
        resolved = runner(manifest_digest_command(image_repo, tag), timeout=300)
        if resolved.returncode != 0:
            failures.append(f"could not resolve {image_repo}:{tag} to a manifest digest (exit {resolved.returncode}): {_tail(resolved.stderr)}")
        else:
            try:
                tag_digest = parse_manifest_digest(resolved.stdout)
            except VerificationError as exc:
                failures.append(str(exc))
    explicit_digest: str | None = None
    if digest:
        try:
            explicit_digest = validate_digest(digest)
        except VerificationError as exc:
            failures.append(str(exc))
    digest_conflict = False
    if explicit_digest is not None and tag_digest is not None and explicit_digest != tag_digest:
        failures.append(f"--digest {explicit_digest} does not match the digest {tag_digest} that {image_repo}:{tag} resolves to")
        digest_conflict = True
    return explicit_digest or tag_digest, tag_digest, digest_conflict


def _ensure_image_present(image_ref: str, runner: CommandRunner, failures: list[str], notes: list[str]) -> None:
    """Ensure the digest reference is available locally, pulling only when absent.

    The inspect-first check mirrors the runtime provider's own ensure path: a
    locally built image (a release candidate verified before publication) is
    used as-is, and a registry reference is pulled. A pull failure is recorded
    and the caller stops before inspecting.
    """
    present = runner(image_present_command(image_ref), timeout=120)
    if present.returncode == 0:
        notes.append(f"{image_ref} was already present locally; pull skipped")
        return
    pulled = runner(image_pull_command(image_ref), timeout=1800)
    if pulled.returncode != 0:
        failures.append(f"could not pull {image_ref} (exit {pulled.returncode}): {_tail(pulled.stderr)}")


def _inspect_contract(
    image_ref: str,
    runner: CommandRunner,
    failures: list[str],
) -> tuple[dict[str, list[str] | None] | None, list[str]]:
    """Inspect the image config and return (observed contract, contract failures)."""
    inspected = runner(image_config_command(image_ref), timeout=120)
    if inspected.returncode != 0:
        failures.append(f"could not inspect {image_ref} (exit {inspected.returncode}): {_tail(inspected.stderr)}")
        return None, []
    try:
        config = parse_image_config(inspected.stdout)
    except VerificationError as exc:
        failures.append(str(exc))
        return None, []
    return observed_contract(config), contract_failures(config)


def _run_image_content(
    *,
    image_ref: str,
    runner: CommandRunner,
    image_content: dict[str, Any],
    failures: list[str],
) -> None:
    """Assert the image bakes none of the LLM-mode rig's test-only artefacts.

    The LLM-mode acceptance rig writes a stub server, an OpenCode config and an
    observer script into the workspace at run time (design section 7); none may
    ship in the production image. The probe runs ``/bin/sh`` against the image's
    own filesystem under deny-all egress and fails, naming the offending path,
    if any of them exists. A probe that cannot run (a non-zero ``docker run``
    with no ``ABSENT`` marker) is a failure too - an unverifiable image must
    never read as clean.
    """
    completed = runner(image_content_command(image_ref), timeout=IMAGE_CONTENT_TIMEOUT_SECONDS)
    observed = (completed.stdout + completed.stderr).strip()
    image_content["ran"] = True
    image_content["exit_code"] = completed.returncode
    image_content["observed"] = _tail(observed)
    present = [path for path in FORBIDDEN_IMAGE_PATHS if path in observed]
    absent = completed.returncode == 0 and "ABSENT" in completed.stdout and not present
    image_content["absent"] = absent
    if not absent:
        detail = f"; found baked test-only artefact(s) {present!r}" if present else f": exit {completed.returncode}; {_tail(observed)}"
        failures.append(f"runner image bakes a test-only air-gap artefact that must never ship{detail}. The LLM-mode stub, OpenCode config and observer are injected into the workspace at run time, never baked into the image (design section 7).")


def _run_acceptance(
    *,
    image_ref: str,
    repo_root: Path,
    runner: CommandRunner,
    acceptance: dict[str, Any],
    failures: list[str],
) -> None:
    """Run the merged acceptance rig against the digest-pinned image.

    The run writes a JUnit report so the number of tests that actually passed is
    verified rather than inferred from pytest's exit code: ``-q`` still exits 0
    when a test is renamed, removed, xfailed or deselected, so the exit code
    alone would let a partial collection masquerade as a clean pass. The report
    is written to a throwaway directory and parsed before it is removed.
    """
    acceptance["environment"] = {ACCEPTANCE_FLAG: "1", ACCEPTANCE_IMAGE_ENV: image_ref}
    with tempfile.TemporaryDirectory(prefix="air-gap-acceptance-") as tmpdir:
        junit_xml = Path(tmpdir) / "acceptance-junit.xml"
        completed = runner(
            build_acceptance_command(junit_xml),
            env=build_acceptance_env(image_ref),
            cwd=repo_root / "backend",
            timeout=ACCEPTANCE_TIMEOUT_SECONDS,
            capture=False,
        )
        summary = parse_junit_summary(junit_xml)
    acceptance["ran"] = True
    acceptance["exit_code"] = completed.returncode
    acceptance["summary"] = summary
    if completed.returncode != 0:
        failures.append(f"air-gap acceptance rigs failed: {', '.join(ACCEPTANCE_TESTS)} exited {completed.returncode}; see the pytest output above. Expected {ACCEPTANCE_EXPECTED_TESTS} passing docker-marked tests.")
    elif summary is None:
        failures.append(f"air-gap acceptance rigs produced no readable JUnit report; cannot confirm {ACCEPTANCE_EXPECTED_TESTS} tests passed")
    elif summary["passed"] != ACCEPTANCE_EXPECTED_TESTS:
        failures.append(
            f"air-gap acceptance rigs passed {summary['passed']} test(s), expected exactly "
            f"{ACCEPTANCE_EXPECTED_TESTS} (collected={summary['total']}, failed={summary['failed']}, "
            f"errors={summary['errors']}, skipped={summary['skipped']}); a renamed, removed, "
            "xfailed or deselected test would otherwise be reported as a clean pass"
        )


def _empty_acceptance_record() -> dict[str, Any]:
    """The acceptance section before any acceptance decision is made."""
    return {
        "ran": False,
        "command": build_acceptance_command(),
        "environment": {},
        "working_directory": "backend",
        "exit_code": None,
        "expected_tests": ACCEPTANCE_EXPECTED_TESTS,
        "summary": None,
    }


def _verify_image(
    *,
    resolved_digest: str | None,
    digest_conflict: bool,
    image_repo: str,
    contract_only: bool,
    root: Path,
    runner: CommandRunner,
    failures: list[str],
    notes: list[str],
    acceptance: dict[str, Any],
    image_content: dict[str, Any],
) -> tuple[dict[str, list[str] | None] | None, list[str]]:
    """Resolve the image, check its contract, verify its content, and run acceptance.

    Returns the observed contract and the contract failures; both are empty when
    a digest could not be resolved or a tag/digest conflict short-circuited it.
    The image-content check (no test-only artefacts baked in) runs before the
    acceptance rig, and a failed content check skips acceptance.
    """
    observed: dict[str, list[str] | None] | None = None
    image_contract_failures: list[str] = []
    if resolved_digest is None:
        failures.append("no image digest could be resolved: supply --tag and/or --digest")
        return observed, image_contract_failures
    if digest_conflict:
        acceptance["skipped_reason"] = "tag/digest mismatch; image not pulled and acceptance not run"
        image_content["skipped_reason"] = "tag/digest mismatch; image not pulled and image-content check not run"
        return observed, image_contract_failures
    image_ref = f"{image_repo}@{resolved_digest}"
    image_content["command"] = image_content_command(image_ref)
    _ensure_image_present(image_ref, runner, failures, notes)
    if failures:
        return observed, image_contract_failures
    observed, image_contract_failures = _inspect_contract(image_ref, runner, failures)
    failures.extend(image_contract_failures)
    contract_ok = observed is not None and not image_contract_failures
    if not contract_ok:
        acceptance["skipped_reason"] = "image contract check failed; acceptance not run"
        image_content["skipped_reason"] = "image contract check failed; image-content check not run"
    elif contract_only:
        acceptance["skipped_reason"] = "--contract-only was requested"
        image_content["skipped_reason"] = "--contract-only was requested"
    else:
        _run_image_content(image_ref=image_ref, runner=runner, image_content=image_content, failures=failures)
        if image_content["absent"] is not True:
            acceptance["skipped_reason"] = "image-content check failed; acceptance not run"
        else:
            _run_acceptance(image_ref=image_ref, repo_root=root, runner=runner, acceptance=acceptance, failures=failures)
    return observed, image_contract_failures


def _resolve_git_commit(root: Path, runner: CommandRunner, notes: list[str]) -> str | None:
    """The repository commit for the evidence, or ``None`` (recorded as a note)."""
    committed = runner(git_commit_command(), cwd=root, timeout=60)
    if committed.returncode == 0 and committed.stdout.strip():
        return committed.stdout.strip()
    notes.append("git commit could not be resolved; the record carries no commit")
    return None


def perform_verification(
    *,
    tag: str | None,
    digest: str | None,
    image_repo: str = DEFAULT_IMAGE_REPO,
    contract_only: bool = False,
    repo_root: Path | None = None,
    runner: CommandRunner = default_runner,
    now: datetime | None = None,
) -> VerificationResult:
    """Verify a published runner image and build its evidence record.

    Every external command goes through ``runner``, so the whole flow is
    exercised with a fake runner in unit tests (no Docker engine required).
    """
    root = repo_root or _REPO_ROOT
    verified_at = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    failures: list[str] = []
    notes: list[str] = []

    resolved_digest, tag_digest, digest_conflict = _resolve_digest(
        tag=tag,
        digest=digest,
        image_repo=image_repo,
        runner=runner,
        failures=failures,
    )

    image_content: dict[str, Any] = {
        "ran": False,
        "command": [],
        "forbidden_paths": list(FORBIDDEN_IMAGE_PATHS),
        "exit_code": None,
        "absent": None,
        "observed": None,
    }
    acceptance = _empty_acceptance_record()
    observed, image_contract_failures = _verify_image(
        resolved_digest=resolved_digest,
        digest_conflict=digest_conflict,
        image_repo=image_repo,
        contract_only=contract_only,
        root=root,
        runner=runner,
        failures=failures,
        notes=notes,
        acceptance=acceptance,
        image_content=image_content,
    )

    git_commit = _resolve_git_commit(root, runner, notes)
    image_ref_value = f"{image_repo}@{resolved_digest}" if resolved_digest else None
    evidence: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        "verified_at": verified_at,
        "ok": not failures,
        "image_repo": image_repo,
        "tag": tag or None,
        "digest": resolved_digest,
        "tag_digest": tag_digest,
        "image_ref": image_ref_value,
        "git_commit": git_commit,
        "contract": {
            "ok": observed is not None and not image_contract_failures,
            "expected": {"entrypoint": list(REQUIRED_ENTRYPOINT), "cmd": list(REQUIRED_CMD)},
            "observed": observed,
            "failures": image_contract_failures,
        },
        "image_content": image_content,
        "acceptance": acceptance,
        "failures": failures,
        "notes": notes,
    }
    return VerificationResult(evidence=evidence, failures=failures)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def _acceptance_status(acceptance: Mapping[str, Any]) -> str:
    """The one-line acceptance status for the summary."""
    if acceptance.get("ran"):
        return f"exit {acceptance.get('exit_code')}"
    return f"not run ({acceptance.get('skipped_reason', 'unknown reason')})"


def _passed_tests_line(acceptance: Mapping[str, Any], summary: Mapping[str, Any]) -> str:
    """The passed-tests line, or the not-recorded fallback when there is no JUnit report."""
    if acceptance.get("ran") and summary:
        return f"- Passed tests: {summary.get('passed')} of {summary.get('total')} collected (failed {summary.get('failed')}, errors {summary.get('errors')}, skipped {summary.get('skipped')})"
    return "- Passed tests: not recorded (no JUnit report)"


def _failures_section(reported: Sequence[str]) -> list[str]:
    """The Markdown failures block, or an empty list when there are none."""
    if not reported:
        return []
    lines = ["## Failures", ""]
    for index, failure in enumerate(reported, start=1):
        lines.append(f"{index}. {failure}")
    lines.append("")
    return lines


def _notes_section(notes: Sequence[str]) -> list[str]:
    """The Markdown notes block, or an empty list when there are none."""
    if not notes:
        return []
    lines = ["## Notes", ""]
    lines.extend(f"- {note}" for note in notes)
    lines.append("")
    return lines


def _image_content_status(image_content: Mapping[str, Any]) -> str:
    """The one-line image-content status for the summary."""
    if not image_content.get("ran"):
        return f"not run ({image_content.get('skipped_reason', 'unknown reason')})"
    if image_content.get("absent"):
        return "PASS (no test-only artefacts)"
    return "FAIL (a test-only artefact was baked in)"


def _evidence_table(
    evidence: Mapping[str, Any],
    contract: Mapping[str, Any],
    observed: Mapping[str, Any],
    result: str,
) -> list[str]:
    """The title and identity/contract table at the top of the summary."""
    expected = contract.get("expected") or {}
    return [
        "# Air-gap runner verification",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Result | **{result}** |",
        f"| Image | `{evidence.get('image_ref')}` |",
        f"| Tag | `{evidence.get('tag') or '-'}` |",
        f"| Digest | `{evidence.get('digest') or '-'}` |",
        f"| Git commit | `{evidence.get('git_commit') or '-'}` |",
        f"| Verified at (UTC) | {evidence.get('verified_at')} |",
        "",
        "## Image contract",
        "",
        f"- Entrypoint: `{observed.get('entrypoint')}` (expected `{expected.get('entrypoint')}`)",
        f"- Cmd: `{observed.get('cmd')}` (expected `{expected.get('cmd')}`)",
        f"- Contract: {'PASS' if contract.get('ok') else 'FAIL'}",
        "",
    ]


def _image_content_section(image_content: Mapping[str, Any]) -> list[str]:
    """The image-content (no test-only artefacts) section of the summary."""
    return [
        "## Image content (no test-only artefacts)",
        "",
        f"- Status: {_image_content_status(image_content)}",
        f"- Forbidden paths: {', '.join(image_content.get('forbidden_paths') or []) or '-'}",
        f"- Command: `{' '.join(image_content.get('command') or []) or '-'}`",
        "",
    ]


def _acceptance_section(acceptance: Mapping[str, Any], summary: Mapping[str, Any]) -> list[str]:
    """The air-gap acceptance-rigs section of the summary."""
    return [
        "## Air-gap acceptance rigs",
        "",
        f"- Status: {_acceptance_status(acceptance)}",
        f"- Expected tests: {acceptance.get('expected_tests')}",
        _passed_tests_line(acceptance, summary),
        f"- Command: `{' '.join(acceptance.get('command') or [])}`",
        "",
    ]


def render_markdown(evidence: Mapping[str, Any]) -> str:
    """A concise Markdown summary of the evidence record."""
    contract = evidence.get("contract") or {}
    observed = contract.get("observed") or {}
    image_content = evidence.get("image_content") or {}
    acceptance = evidence.get("acceptance") or {}
    summary = acceptance.get("summary") or {}
    result = "PASS" if evidence.get("ok") else "FAIL"
    lines = [
        *_evidence_table(evidence, contract, observed, result),
        *_image_content_section(image_content),
        *_acceptance_section(acceptance, summary),
    ]
    lines.extend(_failures_section(evidence.get("failures") or []))
    lines.extend(_notes_section(evidence.get("notes") or []))
    return "\n".join(lines).rstrip() + "\n"


def resolve_output_path(value: str) -> Path:
    """Resolve ``value`` to a path under the current working directory.

    The evidence path is operator-supplied, so it is constrained rather than
    trusted: an absolute path or any path containing a ``..`` component is
    rejected with :class:`ValueError`, and the returned path is anchored to
    :func:`Path.cwd`. A plain relative name (the default) and a nested relative
    path such as ``evidence/run.json`` both resolve normally.
    """
    candidate = Path(value)
    if candidate.is_absolute():
        raise ValueError(f"evidence output path must be relative to the current directory, got absolute path {value!r}")
    if ".." in candidate.parts:
        raise ValueError(f"evidence output path must not contain a '..' component: {value!r}")
    return Path.cwd() / candidate


def write_evidence(path: Path, evidence: Mapping[str, Any]) -> None:
    """Write the evidence record as UTF-8 JSON with a trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    """The command-line interface for the verification step."""
    parser = argparse.ArgumentParser(
        description="Verify the published Bundled Runner air-gap image: contract plus the acceptance rig.",
    )
    parser.add_argument("--tag", default=None, help="Published runner image tag to verify (resolved to its digest).")
    parser.add_argument("--digest", default=None, help="Image digest (sha256:<64 hex>); must match --tag when both are given.")
    parser.add_argument("--image-repo", default=DEFAULT_IMAGE_REPO, help=f"Image repository (default: {DEFAULT_IMAGE_REPO}).")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help=f"Evidence JSON path, relative to the current directory (default: {DEFAULT_OUTPUT}).")
    parser.add_argument("--contract-only", action="store_true", help="Check the image contract only; skip the image-content check and the acceptance rigs.")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: CommandRunner = default_runner,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the verification; return 0 only when every step passed."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.tag and not args.digest:
        parser.error("at least one of --tag or --digest is required")
    try:
        output_path = resolve_output_path(args.output)
    except ValueError as exc:
        print(f"verify-air-gap-runner-release: FAILED - {exc}", file=err)
        return 1

    result = perform_verification(
        tag=args.tag,
        digest=args.digest,
        image_repo=args.image_repo,
        contract_only=args.contract_only,
        runner=runner,
    )
    print(render_markdown(result.evidence), end="", file=out)

    try:
        write_evidence(output_path, result.evidence)
    except OSError as exc:
        print(f"verify-air-gap-runner-release: FAILED - could not write {args.output}: {exc}", file=err)
        return 1
    print(f"verify-air-gap-runner-release: evidence written to {args.output}", file=err)

    if result.failures:
        for failure in result.failures:
            print(f"verify-air-gap-runner-release: FAILED - {failure}", file=err)
        return 1
    print(f"verify-air-gap-runner-release: OK - {result.evidence.get('image_ref')}", file=err)
    return 0


if __name__ == "__main__":
    sys.exit(main())
