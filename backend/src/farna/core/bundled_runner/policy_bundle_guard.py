"""Run-scoped read-only policy bundle guard for the runner (FLOOR-06).

The runner provisions the baked control-plane policy bundle into the job
workspace as a read-only artefact: mode ``0444`` inside a ``0555`` directory,
read back and verified against the run's snapshot pin. Enforcement always uses
the host-side baked bundle and the snapshot pin; the container copy is never
trusted as the authority.

Any runner-managed write targeting the protected path is refused. A
modification or replacement that lands in the workspace (for example a
same-user chmod followed by a write or replace) is detected by the digest and
mode verification, recorded as a ``policy.violation.recorded`` audit event
through the existing background audit mechanism, and fails the node closed.

Scope: this is an in-container artefact guard, not host-compromise protection.
The out-of-process sandbox is the enforced floor; the read-only mode bits block
ordinary writes and replacements by the job user, and verification catches a
same-user bypass.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import posixpath
import shlex
import uuid
from typing import Any, NoReturn, cast

from farna.core.policy_bundle import (
    PolicyBundleError,
    parse_baked_bundle,
)
from farna.policy_bundle_pin import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    POLICY_BUNDLE_READ_ONLY_ARTEFACTS,
    PolicyBundlePin,
)

_log = logging.getLogger(__name__)

POLICY_BUNDLE_WORKSPACE_ROOT = "/home/user"
POLICY_BUNDLE_RELATIVE_DIR = ".farna/policy"
POLICY_BUNDLE_FILENAME = "policy-bundle.json"
POLICY_BUNDLE_READ_ONLY_FILE_MODE = "444"
POLICY_BUNDLE_READ_ONLY_DIR_MODE = "555"
POLICY_BUNDLE_CONTAINER_DIR = f"{POLICY_BUNDLE_WORKSPACE_ROOT}/{POLICY_BUNDLE_RELATIVE_DIR}"
POLICY_BUNDLE_CONTAINER_PATH = f"{POLICY_BUNDLE_CONTAINER_DIR}/{POLICY_BUNDLE_FILENAME}"
POLICY_VIOLATION_EVENT_TYPE = "policy.violation.recorded"
POLICY_BUNDLE_VIOLATION_ACTOR_SOURCE = "runner_policy_bundle_guard"
POLICY_BUNDLE_VIOLATION_LOG_KEY = "policy_bundle.violation_audit_failed"

_IO_TIMEOUT_SECONDS = 30

_EXIT_MISSING = 41
_EXIT_NOT_REGULAR = 42
_EXIT_FILE_MODE = 43
_EXIT_DIR_MODE = 44
_EXIT_DIGEST = 45


class PolicyBundleImmutabilityError(RuntimeError):
    """Raised when a policy bundle operation requires a read-only or baked bundle."""

    error_code = "policy.bundle_immutable"

    def __init__(self, *, operation: str, reason: str) -> None:
        self.operation = operation
        self.reason = reason
        super().__init__(f"policy bundle {operation} refused: {reason}")


class PolicyBundleTamperedError(PolicyBundleImmutabilityError):
    """Raised when the provisioned read-only policy bundle was modified or replaced."""

    error_code = "policy.bundle_tampered"

    def __init__(self, *, reason: str, exit_code: int | None = None) -> None:
        self.exit_code = exit_code
        super().__init__(operation="verify", reason=reason)


def policy_bundle_dir(workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT) -> str:
    """Return the protected policy bundle directory inside a workspace root."""
    root = workspace_root.rstrip("/") or "/"
    return posixpath.join(root, POLICY_BUNDLE_RELATIVE_DIR)


def policy_bundle_path(workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT) -> str:
    """Return the protected policy bundle path inside a workspace root."""
    return posixpath.join(policy_bundle_dir(workspace_root), POLICY_BUNDLE_FILENAME)


def _normalise_workspace_path(path: str, workspace_root: str) -> str:
    """Normalise a workspace path, collapsing duplicate leading slashes and relative paths."""
    normalised = posixpath.normpath(path)
    if not normalised.startswith("/"):
        root = workspace_root.rstrip("/") or "/"
        normalised = posixpath.normpath(posixpath.join(root, normalised))
    if normalised.startswith("//"):
        normalised = "/" + normalised.lstrip("/")
    return normalised


def is_protected_policy_bundle_path(path: str, workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT) -> bool:
    """Return True when *path* addresses the protected bundle file or its directory."""
    candidate = _normalise_workspace_path(path, workspace_root)
    protected_dir = _normalise_workspace_path(policy_bundle_dir(workspace_root), workspace_root)
    return candidate == protected_dir or candidate.startswith(protected_dir + "/")


def _require_read_only_pin(pin: PolicyBundlePin, *, operation: str) -> None:
    if not isinstance(pin, PolicyBundlePin):
        raise PolicyBundleImmutabilityError(operation=operation, reason="policy_bundle_pin_invalid")
    if pin.read_only is not True or pin.artefact not in POLICY_BUNDLE_READ_ONLY_ARTEFACTS:
        raise PolicyBundleImmutabilityError(operation=operation, reason="policy_bundle_not_read_only")


def build_policy_bundle_install_script(bundle_bytes: bytes, *, workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT) -> str:
    """Build the script that writes the baked bundle as a read-only artefact."""
    payload = base64.b64encode(bundle_bytes).decode("ascii")
    bundle_dir = shlex.quote(policy_bundle_dir(workspace_root))
    bundle_path = shlex.quote(policy_bundle_path(workspace_root))
    return (
        "set -eu\n"
        f"dir={bundle_dir}\n"
        f"path={bundle_path}\n"
        'if [ -e "$dir" ] || [ -L "$dir" ] || [ -e "$path" ] || [ -L "$path" ]; then echo policy_bundle_already_present >&2; exit 46; fi\n'
        'mkdir -p "$dir"\n'
        'chmod 755 "$dir"\n'
        f"printf '%s' {shlex.quote(payload)} | base64 -d > \"$dir/.policy-bundle.tmp\"\n"
        'chmod 0444 "$dir/.policy-bundle.tmp"\n'
        'mv "$dir/.policy-bundle.tmp" "$path"\n'
        'chmod 0444 "$path"\n'
        'chmod 0555 "$dir"\n'
        "printf 'policy-bundle-installed\\n'\n"
    )


def build_policy_bundle_verification_script(
    pin: PolicyBundlePin,
    *,
    workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT,
    expected_artefact_sha256: str | None = None,
) -> str:
    """Build the script verifying read-only mode and the exact baked artefact bytes.

    The snapshot pin carries the canonical JSON digest recorded with policy
    decisions; the script compares the exact baked artefact's raw SHA-256 (a
    byte-level integrity check) alongside the read-only mode bits.
    """
    bundle_dir = shlex.quote(policy_bundle_dir(workspace_root))
    bundle_path = shlex.quote(policy_bundle_path(workspace_root))
    artefact_sha256 = expected_artefact_sha256 or hashlib.sha256(BAKED_CONTROL_PLANE_POLICY_BUNDLE).hexdigest()
    expected_digest = shlex.quote(artefact_sha256)
    return (
        "set -eu\n"
        f"dir={bundle_dir}\n"
        f"path={bundle_path}\n"
        'if [ -L "$path" ] || [ ! -e "$path" ]; then echo policy_bundle_missing >&2; exit 41; fi\n'
        'if [ ! -f "$path" ]; then echo policy_bundle_not_regular >&2; exit 42; fi\n'
        "file_mode=$(stat -c '%a' \"$path\" 2>/dev/null || stat -f '%Lp' \"$path\")\n"
        f'if [ "$file_mode" != \'{POLICY_BUNDLE_READ_ONLY_FILE_MODE}\' ]; then echo "policy_bundle_file_mode:$file_mode" >&2; exit 43; fi\n'
        "dir_mode=$(stat -c '%a' \"$dir\" 2>/dev/null || stat -f '%Lp' \"$dir\")\n"
        f'if [ "$dir_mode" != \'{POLICY_BUNDLE_READ_ONLY_DIR_MODE}\' ]; then echo "policy_bundle_dir_mode:$dir_mode" >&2; exit 44; fi\n'
        "if command -v sha256sum >/dev/null 2>&1; then actual=$(sha256sum \"$path\" | awk '{print $1}'); else actual=$(shasum -a 256 \"$path\" | awk '{print $1}'); fi\n"
        f'if [ "$actual" != {expected_digest} ]; then echo policy_bundle_digest_mismatch >&2; exit 45; fi\n'
        "printf 'policy-bundle-ok\\n'\n"
    )


def _classify_verification_failure(result: Any) -> str:
    exit_code = getattr(result, "exit_code", None)
    if exit_code == _EXIT_MISSING:
        return "bundle_missing_or_replaced"
    if exit_code == _EXIT_NOT_REGULAR:
        return "bundle_not_regular_file"
    if exit_code == _EXIT_FILE_MODE:
        return "bundle_not_read_only"
    if exit_code == _EXIT_DIR_MODE:
        return "bundle_directory_not_read_only"
    if exit_code == _EXIT_DIGEST:
        return "bundle_digest_mismatch"
    return f"bundle_verification_failed:{exit_code}"


async def record_policy_violation_event(
    *,
    session_factory: Any,
    org_id: uuid.UUID | str | None,
    run_id: uuid.UUID | str | None,
    pin: PolicyBundlePin | None,
    operation: str,
    reason: str,
    target_path: str | None = None,
    phase: str | None = None,
) -> bool:
    """Record a policy bundle violation through the existing background audit trail."""
    if session_factory is None or org_id is None or run_id is None:
        _log.warning(
            "policy_bundle.violation_event_skipped",
            extra={"operation": operation, "reason": reason, "run_id": str(run_id) if run_id else None},
        )
        return False
    try:
        org_uuid = org_id if isinstance(org_id, uuid.UUID) else uuid.UUID(str(org_id))
        run_uuid = run_id if isinstance(run_id, uuid.UUID) else uuid.UUID(str(run_id))
    except (ValueError, AttributeError, TypeError):
        _log.warning("policy_bundle.violation_event_skipped", extra={"operation": operation, "reason": reason})
        return False
    payload: dict[str, Any] = {
        "run_id": str(run_uuid),
        "operation": operation,
        "reason": reason,
        "provenance": "observed",
    }
    if pin is not None:
        payload["policy_bundle_id"] = pin.bundle_id
        payload["policy_bundle_version"] = pin.version
        payload["policy_bundle_digest"] = pin.digest
    if target_path is not None:
        payload["target_path"] = target_path
    if phase is not None:
        payload["phase"] = phase
    from farna.core.audit_logger.background import append_background_audit_event

    return await append_background_audit_event(
        cast("Any", session_factory),
        org_id=org_uuid,
        event_type=POLICY_VIOLATION_EVENT_TYPE,
        resource_type="run",
        resource_id=run_uuid,
        actor_source=POLICY_BUNDLE_VIOLATION_ACTOR_SOURCE,
        payload_json=payload,
        log_key=POLICY_BUNDLE_VIOLATION_LOG_KEY,
    )


async def install_read_only_policy_bundle(
    provider: Any,
    provider_ref: str,
    *,
    pin: PolicyBundlePin,
    bundle_bytes: bytes,
    workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT,
    session_factory: Any = None,
    org_id: uuid.UUID | str | None = None,
    run_id: uuid.UUID | str | None = None,
) -> None:
    """Write the baked policy bundle into a workspace as a read-only artefact."""
    _require_read_only_pin(pin, operation="install")
    try:
        baked = parse_baked_bundle(bundle_bytes, expected_digest=pin.digest)
    except PolicyBundleError as exc:
        raise PolicyBundleImmutabilityError(operation="install", reason="baked_bundle_invalid") from exc
    if baked.bundle_id != pin.bundle_id or baked.version != pin.version:
        raise PolicyBundleImmutabilityError(operation="install", reason="baked_bundle_does_not_match_pin")
    script = build_policy_bundle_install_script(bundle_bytes, workspace_root=workspace_root)
    result = await provider.exec_command(provider_ref, ["sh", "-c", script], cmd_timeout=_IO_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        detail = (getattr(result, "stderr", "") or "").strip()[:200]
        raise PolicyBundleImmutabilityError(operation="install", reason=f"install_failed:{result.exit_code}:{detail}")
    await verify_read_only_policy_bundle(
        provider,
        provider_ref,
        pin=pin,
        bundle_bytes=bundle_bytes,
        workspace_root=workspace_root,
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        phase="install",
    )


async def verify_read_only_policy_bundle(
    provider: Any,
    provider_ref: str,
    *,
    pin: PolicyBundlePin,
    bundle_bytes: bytes = BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    workspace_root: str = POLICY_BUNDLE_WORKSPACE_ROOT,
    session_factory: Any = None,
    org_id: uuid.UUID | str | None = None,
    run_id: uuid.UUID | str | None = None,
    phase: str = "verification",
) -> None:
    """Verify the provisioned bundle is read-only and unchanged; record and raise on tamper."""
    _require_read_only_pin(pin, operation="verify")
    try:
        baked = parse_baked_bundle(bundle_bytes, expected_digest=pin.digest)
    except PolicyBundleError as exc:
        raise PolicyBundleImmutabilityError(operation="verify", reason="baked_bundle_invalid") from exc
    if baked.bundle_id != pin.bundle_id or baked.version != pin.version:
        raise PolicyBundleImmutabilityError(operation="verify", reason="baked_bundle_does_not_match_pin")
    script = build_policy_bundle_verification_script(
        pin,
        workspace_root=workspace_root,
        expected_artefact_sha256=hashlib.sha256(bundle_bytes).hexdigest(),
    )
    result = await provider.exec_command(provider_ref, ["sh", "-c", script], cmd_timeout=_IO_TIMEOUT_SECONDS)
    if result.exit_code == 0:
        return
    reason = _classify_verification_failure(result)
    await record_policy_violation_event(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        pin=pin,
        operation="modify_or_replace",
        reason=reason,
        target_path=policy_bundle_path(workspace_root),
        phase=phase,
    )
    raise PolicyBundleTamperedError(reason=reason, exit_code=getattr(result, "exit_code", None))


async def reject_policy_bundle_modification(
    *,
    session_factory: Any,
    org_id: uuid.UUID | str | None,
    run_id: uuid.UUID | str | None,
    pin: PolicyBundlePin | None,
    operation: str,
    target_path: str,
) -> NoReturn:
    """Refuse a write or replacement targeting the pinned policy bundle path."""
    await record_policy_violation_event(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        pin=pin,
        operation=operation,
        reason="mutation_refused",
        target_path=target_path,
        phase="write_attempt",
    )
    raise PolicyBundleImmutabilityError(operation=operation, reason=f"mutation_refused:{target_path}")


__all__ = [
    "POLICY_BUNDLE_CONTAINER_DIR",
    "POLICY_BUNDLE_CONTAINER_PATH",
    "POLICY_BUNDLE_FILENAME",
    "POLICY_BUNDLE_READ_ONLY_DIR_MODE",
    "POLICY_BUNDLE_READ_ONLY_FILE_MODE",
    "POLICY_BUNDLE_RELATIVE_DIR",
    "POLICY_BUNDLE_VIOLATION_ACTOR_SOURCE",
    "POLICY_BUNDLE_VIOLATION_LOG_KEY",
    "POLICY_BUNDLE_WORKSPACE_ROOT",
    "POLICY_VIOLATION_EVENT_TYPE",
    "PolicyBundleImmutabilityError",
    "PolicyBundleTamperedError",
    "build_policy_bundle_install_script",
    "build_policy_bundle_verification_script",
    "install_read_only_policy_bundle",
    "is_protected_policy_bundle_path",
    "policy_bundle_dir",
    "policy_bundle_path",
    "record_policy_violation_event",
    "reject_policy_bundle_modification",
    "verify_read_only_policy_bundle",
]
