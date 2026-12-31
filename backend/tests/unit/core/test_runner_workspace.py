"""Unit tests for host workspace path rules (FAR-3546)."""

from __future__ import annotations

import os
import stat
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.core.workspace_paths import (
    DEFAULT_WORKSPACE_SUBPATH,
    SelectedWorkspaceFolder,
    WorkspacePathValidationError,
    default_workspace_host_path,
    default_workspace_path,
    ensure_default_workspace_dir,
    is_filesystem_root,
    validate_docker_host_workspace_path,
    validate_host_workspace_path,
    validate_path_within_root,
)
from farna.core.workspace_selection import _docker_runner_can_access
from farna.launcher.env_contract import LOCAL_WORKSPACE_DIR_ENV, LOCAL_WORKSPACE_HOST_DIR_ENV


class TestFilesystemRootDetection:
    @pytest.mark.parametrize(
        "path",
        [
            "/",
            "//",
            "C:",
            "C:\\",
            "C:/",
            "\\\\server\\share",
            "\\\\server\\share\\",
            "//server/share",
        ],
        ids=["posix-root", "double-slash", "drive-colon", "drive-backslash", "drive-slash", "unc-backslash", "unc-trailing-backslash", "unc-forward"],
    )
    def test_roots_are_detected(self, path: str) -> None:
        assert is_filesystem_root(path) is True

    @pytest.mark.parametrize(
        "path",
        ["/home", "/tmp/workspace", "C:\\Users\\me\\workspace", "\\\\server\\share\\folder", "relative"],
    )
    def test_non_roots_are_not_detected(self, path: str) -> None:
        assert is_filesystem_root(path) is False


class TestValidateHostWorkspacePath:
    def test_accepts_existing_directory_and_returns_canonical_path(self, tmp_path: Path) -> None:
        folder = tmp_path / "project"
        folder.mkdir()
        assert validate_host_workspace_path(str(folder)) == folder.resolve()

    def test_rejects_non_string(self) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(123)
        assert excinfo.value.code == "workspace_path_invalid"

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_rejects_empty(self, raw: str) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(raw)
        assert excinfo.value.code == "workspace_path_empty"

    def test_rejects_control_characters(self, tmp_path: Path) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(f"{tmp_path}\x00bad")
        assert excinfo.value.code == "workspace_path_invalid"

    def test_rejects_traversal_components(self, tmp_path: Path) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(f"{tmp_path}/../{tmp_path.name}")
        assert excinfo.value.code == "workspace_path_traversal"

    def test_rejects_filesystem_root(self) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path("/")
        assert excinfo.value.code == "workspace_path_root_forbidden"

    def test_rejects_relative_path(self) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path("relative/workspace")
        assert excinfo.value.code == "workspace_path_not_absolute"

    def test_rejects_missing_path(self, tmp_path: Path) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(str(tmp_path / "missing"))
        assert excinfo.value.code == "workspace_path_not_found"

    def test_rejects_file_path(self, tmp_path: Path) -> None:
        file_path = tmp_path / "not-a-folder"
        file_path.write_text("x", encoding="utf-8")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(str(file_path))
        assert excinfo.value.code == "workspace_path_not_directory"

    def test_resolves_symlink_to_real_path(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        target.mkdir()
        link = tmp_path / "link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable on this host")
        assert validate_host_workspace_path(str(link)) == target.resolve()

    def test_symlink_to_root_is_refused(self, tmp_path: Path) -> None:
        link = tmp_path / "root-link"
        try:
            link.symlink_to(Path("/"), target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable on this host")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(str(link))
        assert excinfo.value.code == "workspace_path_root_forbidden"

    def test_validate_within_root_accepts_root_child_and_file(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        child = root / "sub"
        child.mkdir(parents=True)
        file_path = child / "notes.txt"
        file_path.write_text("x", encoding="utf-8")
        assert validate_path_within_root(child, root) == child.resolve()
        assert validate_path_within_root(root, root) == root.resolve()
        assert validate_path_within_root(file_path, root) == file_path.resolve()

    def test_validate_within_root_rejects_symlink_escape(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        link = root / "escape"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable on this host")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_path_within_root(link, root)
        assert excinfo.value.code == "workspace_path_outside_root"


class TestDefaultWorkspaceDir:
    def test_default_path_honours_home_without_override(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(LOCAL_WORKSPACE_DIR_ENV, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        assert default_workspace_path() == tmp_path / "home" / Path(*DEFAULT_WORKSPACE_SUBPATH)

    def test_env_override_is_used(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        override = tmp_path / "custom"
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(override))
        assert default_workspace_path() == override

    def test_create_is_idempotent_and_preserves_existing_content(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        workspace = tmp_path / "home" / ".farna-control" / "workspace"
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(workspace))
        created = ensure_default_workspace_dir()
        assert created == workspace.resolve()
        assert created.is_dir()
        if os.name != "nt":
            assert stat.S_IMODE(created.stat().st_mode) == 0o700
        marker = created / "keep.txt"
        marker.write_text("keep me", encoding="utf-8")
        # Second call must not recreate or empty the folder.
        again = ensure_default_workspace_dir()
        assert again == created
        assert marker.read_text(encoding="utf-8") == "keep me"

    def test_existing_directory_permissions_are_not_changed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        workspace = tmp_path / "existing"
        workspace.mkdir(mode=0o755)
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(workspace))
        assert ensure_default_workspace_dir() == workspace.resolve()
        if os.name != "nt":
            assert stat.S_IMODE(workspace.stat().st_mode) == 0o755

    def test_root_override_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, "/")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_root_forbidden"

    def test_relative_override_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, "relative/workspace")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_not_absolute"

    def test_traversal_override_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, f"{tmp_path}/../escape")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_traversal"

    def test_file_at_target_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        target = tmp_path / "not-a-dir"
        target.write_text("x", encoding="utf-8")
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(target))
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_not_directory"


class TestDefensivePathBranches:
    def test_empty_string_is_not_a_root(self) -> None:
        assert is_filesystem_root("") is False

    def test_tilde_expanding_to_root_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", "/")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path("~")
        assert excinfo.value.code == "workspace_path_root_forbidden"

    def test_resolve_oserror_is_typed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        folder = tmp_path / "folder"
        folder.mkdir()

        def _denied(self: Path, strict: bool = False) -> Path:
            del self, strict
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "resolve", _denied)
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_host_workspace_path(str(folder))
        assert excinfo.value.code == "workspace_path_unresolvable"

    def test_default_mkdir_oserror_is_typed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        target = tmp_path / "new-workspace"
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(target))

        def _denied(self: Path, *args: object, **kwargs: object) -> None:
            del self, args, kwargs
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "mkdir", _denied)
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_uncreatable"

    def test_default_resolve_oserror_is_typed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        workspace = tmp_path / "existing-workspace"
        workspace.mkdir()
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(workspace))

        def _denied(self: Path, strict: bool = False) -> Path:
            del self, strict
            raise PermissionError("denied")

        monkeypatch.setattr(Path, "resolve", _denied)
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_unresolvable"

    def test_default_symlink_to_root_is_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        link = tmp_path / "root-link"
        try:
            link.symlink_to(Path("/"), target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable on this host")
        monkeypatch.setenv(LOCAL_WORKSPACE_DIR_ENV, str(link))
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            ensure_default_workspace_dir()
        assert excinfo.value.code == "workspace_path_root_forbidden"


class TestDockerHostPathMapping:
    def test_absent_host_mapping_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(LOCAL_WORKSPACE_HOST_DIR_ENV, raising=False)
        assert default_workspace_host_path() is None

    def test_configured_host_mapping_is_returned(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "/srv/farna/workspace")
        assert default_workspace_host_path() == "/srv/farna/workspace"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/srv/farna/workspace", "/srv/farna/workspace"),
            ("C:\\Users\\me\\workspace", "C:\\Users\\me\\workspace"),
            ("\\\\server\\share\\workspace", "\\\\server\\share\\workspace"),
        ],
    )
    def test_accepts_posix_windows_and_unc_absolute_paths(self, raw: str, expected: str) -> None:
        assert validate_docker_host_workspace_path(raw) == expected

    @pytest.mark.parametrize(
        ("raw", "code"),
        [
            ("", "workspace_path_empty"),
            ("relative/workspace", "workspace_path_not_absolute"),
            ("C:relative", "workspace_path_not_absolute"),
            ("/srv/../escape", "workspace_path_traversal"),
            ("/", "workspace_path_root_forbidden"),
            ("C:\\", "workspace_path_root_forbidden"),
            ("\\\\server\\share", "workspace_path_root_forbidden"),
            ("/srv/bad\x00name", "workspace_path_invalid"),
        ],
        ids=[
            "empty",
            "relative",
            "drive-relative",
            "traversal",
            "posix-root",
            "drive-root",
            "unc-root",
            "control-char",
        ],
    )
    def test_refuses_invalid_mapped_host_paths(self, raw: str, code: str) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_docker_host_workspace_path(raw)
        assert excinfo.value.code == code

    def test_non_string_is_refused(self) -> None:
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            validate_docker_host_workspace_path(123)
        assert excinfo.value.code == "workspace_path_invalid"

    def test_invalid_configured_mapping_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(LOCAL_WORKSPACE_HOST_DIR_ENV, "relative/workspace")
        with pytest.raises(WorkspacePathValidationError) as excinfo:
            default_workspace_host_path()
        assert excinfo.value.code == "workspace_path_not_absolute"


@pytest.mark.skipif(sys.platform != "linux", reason="Docker uid access check is Linux-only")
class TestDockerRunnerFolderAccess:
    @staticmethod
    def _folder(read_only: bool = False) -> SelectedWorkspaceFolder:
        return SelectedWorkspaceFolder(
            id=uuid.uuid4(),
            name="Folder",
            path="/srv/folder",
            read_only=read_only,
        )

    @staticmethod
    def _stat(monkeypatch: pytest.MonkeyPatch, *, uid: int, gid: int, mode: int) -> None:
        monkeypatch.setattr(Path, "stat", lambda self: SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode))

    def test_owner_uid_1001_can_access(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stat(monkeypatch, uid=1001, gid=0, mode=0o0700)
        assert _docker_runner_can_access(self._folder()) is True

    def test_group_gid_1001_can_access(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stat(monkeypatch, uid=0, gid=1001, mode=0o0770)
        assert _docker_runner_can_access(self._folder()) is True

    def test_other_bits_can_access(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stat(monkeypatch, uid=0, gid=0, mode=0o0007)
        assert _docker_runner_can_access(self._folder()) is True

    def test_missing_permission_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stat(monkeypatch, uid=1000, gid=1000, mode=0o0700)
        assert _docker_runner_can_access(self._folder()) is False

    def test_read_only_only_requires_read_and_execute(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stat(monkeypatch, uid=1000, gid=1000, mode=0o0005)
        assert _docker_runner_can_access(self._folder(read_only=True)) is True

    def test_mapped_path_is_assumed_accessible(self) -> None:
        mapped = SelectedWorkspaceFolder(
            id=uuid.uuid4(),
            name="Mapped",
            path="/var/lib/farna/workspace",
            read_only=False,
            docker_host_path="/host/workspace",
            docker_host_mapped=True,
        )
        assert _docker_runner_can_access(mapped) is True

    def test_stat_error_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(self: Path) -> object:
            del self
            raise OSError("stat failed")

        monkeypatch.setattr(Path, "stat", _boom)
        assert _docker_runner_can_access(self._folder()) is False


class TestLauncherWorkspaceEnvExport:
    def test_export_local_workspace_env_sets_only_non_empty_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from farna.launcher.config_source import export_local_workspace_env

        # Isolate the process environment at the writer: export mutates
        # os.environ directly, so point os.environ at a disposable copy.
        isolated = dict(os.environ)
        isolated.pop(LOCAL_WORKSPACE_DIR_ENV, None)
        isolated.pop(LOCAL_WORKSPACE_HOST_DIR_ENV, None)
        monkeypatch.setattr(os, "environ", isolated)
        export_local_workspace_env({LOCAL_WORKSPACE_DIR_ENV: "", LOCAL_WORKSPACE_HOST_DIR_ENV: ""})
        assert LOCAL_WORKSPACE_DIR_ENV not in os.environ
        assert LOCAL_WORKSPACE_HOST_DIR_ENV not in os.environ
        export_local_workspace_env(
            {
                LOCAL_WORKSPACE_DIR_ENV: "/srv/custom-workspace",
                LOCAL_WORKSPACE_HOST_DIR_ENV: "/host/custom-workspace",
            }
        )
        assert os.environ[LOCAL_WORKSPACE_DIR_ENV] == "/srv/custom-workspace"
        assert os.environ[LOCAL_WORKSPACE_HOST_DIR_ENV] == "/host/custom-workspace"

    def test_workspace_env_names_are_persisted_runtime_keys(self) -> None:
        from farna.launcher.config_source import _RUNTIME_KEY_NAMES

        assert LOCAL_WORKSPACE_DIR_ENV in _RUNTIME_KEY_NAMES
        assert LOCAL_WORKSPACE_HOST_DIR_ENV in _RUNTIME_KEY_NAMES
