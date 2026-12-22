"""Unit tests for host workspace path rules (FAR-3546)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from farna.core.workspace_paths import (
    DEFAULT_WORKSPACE_SUBPATH,
    WorkspacePathValidationError,
    default_workspace_path,
    ensure_default_workspace_dir,
    is_filesystem_root,
    validate_host_workspace_path,
    validate_path_within_root,
)
from farna.launcher.env_contract import LOCAL_WORKSPACE_DIR_ENV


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

    def test_validate_within_root_accepts_root_and_child(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        child = root / "sub"
        child.mkdir(parents=True)
        assert validate_path_within_root(child, root) == child.resolve()
        assert validate_path_within_root(root, root) == root.resolve()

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
