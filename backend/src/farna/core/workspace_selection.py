"""Dispatch-time allowlist resolution and mount audit for runner workspaces.

Shared by the Docker bundled-runner provisioning path and the OS-sandboxed
local provider so both resolve the profile's ``workspace_folder_id`` against
the organisation's CURRENT allowlist immediately before workspace creation,
fail closed, and emit the same path-free audit events.

Resolution rules:

- ``config_json.workspace_path`` is refused (``workspace_path_not_allowed``):
  an environment profile may never name a host path directly.
- ``config_json.workspace_folder_id`` selects one allowlisted folder by UUID;
  the folder is re-read from the organisation's allowlist for THIS dispatch and
  its stored canonical path is re-validated on disk. A removed folder, a
  changed/retargeted path or a removed directory is refused.
- An empty/absent selection keeps the provider's default ephemeral workspace.
- The selected folder is revalidated by the caller/provider at mount time; no
  host path is ever included in an audit payload or refusal log detail.

Container-to-host default mapping (Compose): when the app runs in a container
whose default workspace folder is mounted from a host path, the operator sets
``FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`` to the Docker-daemon-visible host
path of that same folder. The translation applies to the seeded default
allowlist entry (matched by its deterministic id and canonical path) AND to any
custom allowlisted folder that lives under the app-visible default workspace
root (its relative path is appended to the host root). A custom folder outside
that mapped root is refused (``workspace_host_mapping_unavailable``) rather
than silently binding a container path on the Docker host. The mapped value
comes exclusively from that server-side configuration — never from profile
input, the database or the API. Local routing keeps the in-container path.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from farna.core.workspace_errors import PendingWorkspaceSelection
from farna.core.workspace_paths import (
    SelectedWorkspaceFolder,
    WorkspacePathValidationError,
    default_workspace_host_path,
    default_workspace_path,
    validate_docker_host_workspace_path,
    validate_host_workspace_path,
)

__all__ = [
    "SUPPORTED_WORKSPACE_PROVIDERS",
    "PendingWorkspaceSelection",
    "WorkspaceSelectionRefusedError",
    "build_workspace_audit_payload",
    "emit_workspace_mount_audit",
    "reject_unsupported_workspace_selection",
    "resolve_selected_workspace",
    "validate_profile_workspace_selection",
    "validate_profile_workspace_selection_for_dispatch",
]

_log = logging.getLogger(__name__)

#: Providers that can mount an allowlisted host workspace folder.
SUPPORTED_WORKSPACE_PROVIDERS = frozenset({"local", "runner_docker"})


class WorkspaceSelectionRefusedError(ValueError):
    """A dispatch workspace selection was refused (fail closed).

    ``code`` is a stable discriminator the dispatch layer maps onto its typed
    refusal; ``folder_id`` identifies the allowlist entry when one was parsed.
    The ``detail`` is operator-facing and intentionally contains no host path.
    """

    def __init__(self, code: str, detail: str, *, folder_id: uuid.UUID | None = None) -> None:
        self.code = code
        self.detail = detail
        self.folder_id = folder_id
        super().__init__(f"{code}: {detail}")


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def reject_unsupported_workspace_selection(profile_config: Any, provider_type: str) -> None:
    """Refuse a workspace selection on a provider that cannot mount it.

    Only ``local`` and ``runner_docker`` implement host workspace folders. A
    profile on any other provider carrying ``workspace_folder_id`` or
    ``workspace_path`` must fail closed rather than silently ignoring the
    selection (which would run in an ephemeral workspace with no mount and no
    audit record).
    """
    if provider_type in SUPPORTED_WORKSPACE_PROVIDERS:
        return
    cfg = profile_config if isinstance(profile_config, dict) else {}
    raw_id = cfg.get("workspace_folder_id")
    has_selection = "workspace_path" in cfg or (raw_id is not None and raw_id != "")
    if not has_selection:
        return
    raise WorkspaceSelectionRefusedError(
        "workspace_selection_unsupported",
        f"Environment profile provider '{provider_type}' does not support host workspace selection. Use a local or runner_docker profile, or clear config_json.workspace_folder_id / workspace_path.",
        folder_id=_parse_uuid(raw_id) if isinstance(raw_id, str) else None,
    )


def build_workspace_audit_payload(
    *,
    provider_type: str,
    run_id: str | None = None,
    node_id: str | None = None,
    profile_id: str,
    folder_id: uuid.UUID | str | None = None,
    is_default: bool | None = None,
    read_only: bool | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    """Build a path-free audit payload for a workspace mount/refusal decision.

    Only identifiers, booleans and outcome codes are emitted — a host path is
    never persisted to the audit log (the allowlist management API is the only
    surface that returns a resolved path). ``run_id`` / ``node_id`` are omitted
    when the decision happens outside a run dispatch (route resolution and the
    environment-profile sandbox test carry no run/node).
    """
    payload: dict[str, Any] = {
        "provider_type": provider_type,
        "profile_id": profile_id,
    }
    if run_id is not None:
        payload["run_id"] = run_id
    if node_id is not None:
        payload["node_id"] = node_id
    if folder_id is not None:
        payload["folder_id"] = str(folder_id)
    if is_default is not None:
        payload["is_default"] = is_default
    if read_only is not None:
        payload["read_only"] = read_only
    if code is not None:
        payload["code"] = code
    return payload


async def emit_workspace_mount_audit(
    session_factory: Any | None,
    org_uuid: uuid.UUID | None,
    *,
    event_type: str,
    resource_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    """Record one workspace mount/refusal decision (best effort, loud log)."""
    if org_uuid is None:
        return
    try:
        from farna.core.audit_logger.background import append_background_audit_event

        if session_factory is not None:
            factory: Any = session_factory
        else:
            from farna.db.session import AsyncSessionLocal

            factory = AsyncSessionLocal
        await append_background_audit_event(
            factory,
            org_id=org_uuid,
            event_type=event_type,
            resource_type="runner_workspace_folder",
            resource_id=resource_id,
            actor_source="runner_dispatch",
            payload_json=payload,
            log_key="runner_dispatch.workspace_audit_failed",
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        # The mount decision itself still fails closed in the caller; an audit
        # failure must not replace the typed refusal (best-effort with a log).
        _log.warning("runner_dispatch.workspace_mount_audit_failed", exc_info=True)


_DOCKER_RUNNER_UID = 1001
_DOCKER_RUNNER_GID = 1001


def _docker_runner_can_access(folder: SelectedWorkspaceFolder) -> bool:
    """Check the host folder is accessible to Docker's workspace user (1001).

    Only enforced on Linux for a path visible to this process (a daemon-mapped
    Compose path is owned/initialised by ``workspace-init`` and Docker Desktop
    on macOS/Windows virtualises ownership, so the host bits are unreliable
    there). The Docker provider runs every workspace container as 1001:1001;
    an owner-only native default folder (0700) would otherwise pass dispatch
    and fail later with an opaque container EACCES.
    """
    if sys.platform != "linux" or folder.docker_host_mapped:
        return True
    try:
        status = Path(folder.path).stat()
    except OSError:
        return False
    required = 0o5 if folder.read_only else 0o7
    if status.st_uid == _DOCKER_RUNNER_UID:
        actual = (status.st_mode >> 6) & 0o7
    elif status.st_gid == _DOCKER_RUNNER_GID:
        actual = (status.st_mode >> 3) & 0o7
    else:
        actual = status.st_mode & 0o7
    return (actual & required) == required


async def _docker_host_path_for_selected(
    selected: SelectedWorkspaceFolder,
    org_uuid: uuid.UUID,
) -> SelectedWorkspaceFolder:
    """Translate a container-visible workspace path to the Docker host path.

    Translate an app-visible path to the Docker daemon's host-visible path.

    The default entry maps to the configured host root; a custom entry below
    the app-visible default root maps by appending its relative path. Entries
    outside that root are refused.
    """
    from farna.core.workspace_allowlist import default_workspace_folder_id

    try:
        host_path = await asyncio.to_thread(default_workspace_host_path)
    except WorkspacePathValidationError:
        raise WorkspaceSelectionRefusedError(
            "workspace_host_mapping_invalid",
            "The configured default workspace host path is invalid; correct FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR.",
            folder_id=selected.id,
        ) from None
    if host_path is None:
        return selected
    try:
        configured_default = await asyncio.to_thread(validate_host_workspace_path, str(default_workspace_path()))
    except WorkspacePathValidationError:
        raise WorkspaceSelectionRefusedError(
            "workspace_host_mapping_mismatch",
            "The configured default workspace folder is unavailable, so its host mapping cannot be applied.",
            folder_id=selected.id,
        ) from None
    is_default_entry = selected.is_default and selected.id == default_workspace_folder_id(org_uuid, selected.path)
    if str(configured_default) == selected.path:
        # The seeded default entry, or a default folder path removed and
        # re-added as a custom entry (read-only switch): both map to the host
        # root. The canonical path is unique, so there is at most one entry.
        if host_path == selected.path:
            return selected
        # ``dataclasses.replace`` already returns the concrete dataclass to mypy,
        # but SonarCloud only sees the stdlib's ``_DataclassInstance`` return
        # type (S5886/S5890). Cast for the analyser and tell mypy it is deliberate.
        return cast(  # type: ignore[redundant-cast]
            SelectedWorkspaceFolder,
            replace(selected, docker_host_path=host_path, docker_host_mapped=True),
        )
    if is_default_entry:
        raise WorkspaceSelectionRefusedError(
            "workspace_host_mapping_mismatch",
            "The configured default workspace host path does not correspond to the selected default allowlist folder.",
            folder_id=selected.id,
        )
    try:
        relative = Path(selected.path).relative_to(configured_default)
    except ValueError:
        raise WorkspaceSelectionRefusedError(
            "workspace_host_mapping_unavailable",
            "This containerised deployment maps only the default workspace folder to the Docker host. Add the custom folder inside the default workspace folder (subfolders are translated automatically), or use a native install where the app and Docker daemon share the filesystem.",
            folder_id=selected.id,
        ) from None
    host_root = host_path.replace("\\", "/").rstrip("/")
    mapped_raw = f"{host_root}/{relative.as_posix()}"
    try:
        mapped = validate_docker_host_workspace_path(mapped_raw)
    except WorkspacePathValidationError:
        raise WorkspaceSelectionRefusedError(
            "workspace_host_mapping_invalid",
            "The mapped Docker host workspace path is invalid; correct FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR.",
            folder_id=selected.id,
        ) from None
    if mapped == selected.path:
        return selected
    return cast(  # type: ignore[redundant-cast]
        SelectedWorkspaceFolder,
        replace(selected, docker_host_path=mapped, docker_host_mapped=True),
    )


def _parse_workspace_selection(profile_config: Any, provider_type: str) -> uuid.UUID | None:
    cfg = profile_config if isinstance(profile_config, dict) else {}
    reject_unsupported_workspace_selection(cfg, provider_type)
    if "workspace_path" in cfg:
        raise WorkspaceSelectionRefusedError(
            "workspace_path_not_allowed",
            "The environment profile names a raw workspace_path. Host paths are never accepted directly: add the folder to the runner workspace allowlist and set workspace_folder_id instead.",
        )
    raw_id = cfg.get("workspace_folder_id")
    if raw_id is None or raw_id == "":
        return None
    if not isinstance(raw_id, str):
        raise WorkspaceSelectionRefusedError(
            "workspace_folder_id_invalid",
            "config_json.workspace_folder_id must be a UUID string naming an allowlisted workspace folder.",
        )
    folder_id = _parse_uuid(raw_id)
    if folder_id is None:
        raise WorkspaceSelectionRefusedError(
            "workspace_folder_id_invalid",
            "config_json.workspace_folder_id must be a UUID string naming an allowlisted workspace folder.",
        )
    return folder_id


async def _resolve_allowlisted_folder(
    session: Any,
    *,
    org_uuid: uuid.UUID,
    folder_id: uuid.UUID,
    provider_type: str,
) -> Any:
    from farna.core.workspace_allowlist import get_runner_workspace_folder, revalidate_selected_folder

    try:
        folder = await get_runner_workspace_folder(session, org_uuid, folder_id, seed_default=True)
    except WorkspacePathValidationError as exc:
        # A misconfigured default workspace path on a never-seeded org fails
        # the first-read seed. Raise the typed refusal with a path-free detail
        # (the raw validation message names the host path) and let the caller
        # emit the refusal audit.
        raise WorkspaceSelectionRefusedError(
            _WORKSPACE_ALLOWLIST_UNAVAILABLE_CODE,
            f"The organisation's runner workspace allowlist could not be initialised because the default workspace folder is misconfigured ({exc.code}); correct the default workspace path configuration.",
            folder_id=folder_id,
        ) from None
    if folder is None:
        raise WorkspaceSelectionRefusedError(
            "workspace_folder_not_allowlisted",
            f"Workspace folder {folder_id} is not in this organisation's runner workspace allowlist. Add it in Admin > Runners > Workspace folders and update the environment profile.",
            folder_id=folder_id,
        )
    try:
        validated = await asyncio.to_thread(revalidate_selected_folder, folder)
    except WorkspacePathValidationError:
        raise WorkspaceSelectionRefusedError(
            "workspace_folder_unavailable",
            f"Allowlisted workspace folder '{folder.name}' is no longer available; re-check the folder in Admin > Runners > Workspace folders.",
            folder_id=folder_id,
        ) from None
    if provider_type == "local" and validated.read_only:
        raise WorkspaceSelectionRefusedError(
            "workspace_read_only_unsupported",
            "The OS-sandboxed local runner cannot enforce a read-only host workspace; select a read-write folder or use the Docker runner.",
            folder_id=validated.id,
        )
    return validated


async def validate_profile_workspace_selection(
    session: Any,
    *,
    org_id: Any,
    profile_config: Any,
    provider_type: str,
) -> None:
    """Validate a profile's workspace selection at save time (fail closed).

    Applies the same shared rules as dispatch-time resolution (supported
    provider, UUID format, current allowlist membership, on-disk availability
    and read-only capability) WITHOUT a dispatch's Docker host-mapping or
    runner-uid access checks, which depend on the runtime environment and are
    re-validated at dispatch. Raises :class:`WorkspaceSelectionRefusedError`
    with a typed, path-free detail. No selection is a no-op.
    """
    folder_id = _parse_workspace_selection(profile_config, provider_type)
    if folder_id is None:
        return
    org_uuid = _parse_uuid(org_id)
    if org_uuid is None:
        raise WorkspaceSelectionRefusedError(
            _WORKSPACE_ALLOWLIST_UNAVAILABLE_CODE,
            _ORG_CONTEXT_MISSING_MESSAGE,
            folder_id=folder_id,
        )
    await _resolve_allowlisted_folder(
        session,
        org_uuid=org_uuid,
        folder_id=folder_id,
        provider_type=provider_type,
    )


async def resolve_selected_workspace(
    *,
    profile_config: Any,
    org_id: Any,
    session_factory: Any | None,
    provider_type: str,
) -> SelectedWorkspaceFolder | None:
    """Resolve and validate the profile's allowlisted folder from current state.

    Returns ``None`` when the profile selects no workspace folder. Raises
    :class:`WorkspaceSelectionRefusedError` (fail closed, path-free detail) when a
    selection is present but invalid, no longer allowlisted, unavailable, or
    unsupported by the selected provider.
    """
    folder_id = _parse_workspace_selection(profile_config, provider_type)
    if folder_id is None:
        return None
    org_uuid = _parse_uuid(org_id)
    if org_uuid is None:
        raise WorkspaceSelectionRefusedError(
            _WORKSPACE_ALLOWLIST_UNAVAILABLE_CODE,
            _ORG_CONTEXT_MISSING_MESSAGE,
            folder_id=folder_id,
        )

    from farna.db.background import background_session

    async with background_session(org_uuid, session_factory=cast("Any", session_factory)) as session:
        validated = await _resolve_allowlisted_folder(
            session,
            org_uuid=org_uuid,
            folder_id=folder_id,
            provider_type=provider_type,
        )
    selected = SelectedWorkspaceFolder(
        id=validated.id,
        name=validated.name,
        path=validated.path,
        read_only=validated.read_only,
        is_default=validated.is_default,
    )
    if provider_type == _RUNNER_DOCKER_PROVIDER:
        selected = await _docker_host_path_for_selected(selected, org_uuid)
        if not await asyncio.to_thread(_docker_runner_can_access, selected):
            raise WorkspaceSelectionRefusedError(
                "workspace_folder_not_accessible_to_runner",
                f"Allowlisted workspace folder '{selected.name}' is not accessible to the Docker runner user (uid/gid 1001). Grant uid/gid 1001 read/write access (for example chgrp 1001 and chmod 0770) or select a folder it can access.",
                folder_id=selected.id,
            )
    return selected


async def validate_profile_workspace_selection_for_dispatch(
    session: Any,
    *,
    org_id: Any,
    profile_config: Any,
    provider_type: str,
) -> None:
    """Validate a profile workspace selection with the dispatch-time runtime checks.

    Mirrors :func:`resolve_selected_workspace` (including Docker host mapping
    and runner-user access) on the caller's session/RLS context so a preflight
    cannot report ready for a workspace dispatch will refuse. No selection is a
    no-op.
    """
    folder_id = _parse_workspace_selection(profile_config, provider_type)
    if folder_id is None:
        return
    org_uuid = _parse_uuid(org_id)
    if org_uuid is None:
        raise WorkspaceSelectionRefusedError(
            _WORKSPACE_ALLOWLIST_UNAVAILABLE_CODE,
            _ORG_CONTEXT_MISSING_MESSAGE,
            folder_id=folder_id,
        )
    validated = await _resolve_allowlisted_folder(
        session,
        org_uuid=org_uuid,
        folder_id=folder_id,
        provider_type=provider_type,
    )
    selected = SelectedWorkspaceFolder(
        id=validated.id,
        name=validated.name,
        path=validated.path,
        read_only=validated.read_only,
        is_default=validated.is_default,
    )
    if provider_type == _RUNNER_DOCKER_PROVIDER:
        selected = await _docker_host_path_for_selected(selected, org_uuid)
        if not await asyncio.to_thread(_docker_runner_can_access, selected):
            raise WorkspaceSelectionRefusedError(
                "workspace_folder_not_accessible_to_runner",
                f"Allowlisted workspace folder '{selected.name}' is not accessible to the Docker runner user (uid/gid 1001). Grant uid/gid 1001 read/write access (for example chgrp 1001 and chmod 0770) or select a folder it can access.",
                folder_id=selected.id,
            )


_RUNNER_DOCKER_PROVIDER = next(iter(SUPPORTED_WORKSPACE_PROVIDERS - {"local"}))


_WORKSPACE_ALLOWLIST_UNAVAILABLE_CODE = "workspace_allowlist_unavailable"


_ORG_CONTEXT_MISSING_MESSAGE = "The organisation context is missing, so the workspace allowlist cannot be checked."
