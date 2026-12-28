"""Unit tests for ``scripts/resolve_coexistence_release_tags.py`` (FAR-3151).

The coexistence rehearsal pairs the previous published stable release with the
next target (an immutable RC at the release boundary, or the checkout on the
weekly schedule). These tests pin the predecessor selection rules, the explicit
``--from-tag`` verification, every refusal path, and the ``GITHUB_OUTPUT``
key=value contract the workflow consumes.
"""

from __future__ import annotations

import subprocess
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "scripts" / "resolve_coexistence_release_tags.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/resolve_coexistence_release_tags.py)")

_loader = SourceFileLoader("resolve_coexistence_release_tags", str(script_path))
mod = module_from_spec(spec_from_loader("resolve_coexistence_release_tags", _loader))
sys.modules[mod.__name__] = mod
_loader.exec_module(mod)

TagResolutionError = mod.TagResolutionError
resolve_previous_release = mod.resolve_previous_release


def _main(monkeypatch: pytest.MonkeyPatch, args: list[str], tags: set[str]) -> int:
    monkeypatch.setattr(mod, "list_git_tags", lambda repo: set(tags))
    return mod.main(args)


# --------------------------------------------------------------------------
# Predecessor selection
# --------------------------------------------------------------------------


def test_new_release_candidate_selects_greatest_stable_below_its_base() -> None:
    tags = {"v0.4.8", "v0.4.9", "v0.4.10", "v0.4.11-rc1", "v0.4.11-rc2"}

    assert resolve_previous_release(tags, "v0.4.11-rc1") == "v0.4.10"


def test_recut_rehearses_from_previous_stable_not_its_own_base() -> None:
    """A recut ``v0.4.10-rc2`` must rehearse from ``v0.4.9``, never ``v0.4.10``."""
    tags = {"v0.4.9", "v0.4.10", "v0.4.10-rc1", "v0.4.10-rc2", "v0.5.0"}

    assert resolve_previous_release(tags, "v0.4.10-rc2") == "v0.4.9"
    assert resolve_previous_release(tags, "v0.4.10") == "v0.4.9"


def test_weekly_shape_selects_the_newest_stable_tag() -> None:
    tags = {"v0.4.9", "v0.4.10", "v0.5.0-rc1", "v0.4.11", "not-a-release", "bundle-v9.9.9"}

    assert resolve_previous_release(tags, "") == "v0.4.11"
    assert resolve_previous_release(tags, "head") == "v0.4.11"


def test_order_is_numeric_not_lexicographic() -> None:
    tags = {"v0.4.9", "v0.4.10"}

    assert resolve_previous_release(tags, "v0.4.11-rc1") == "v0.4.10"


def test_no_stable_tag_at_all_is_refused() -> None:
    with pytest.raises(TagResolutionError, match="no published stable"):
        resolve_previous_release({"v0.4.11-rc1", "latest"}, "v0.4.11-rc1")


def test_no_stable_tag_strictly_below_candidate_is_refused() -> None:
    with pytest.raises(TagResolutionError, match="strictly below"):
        resolve_previous_release({"v0.4.10"}, "v0.4.10-rc2")
    with pytest.raises(TagResolutionError, match="strictly below"):
        resolve_previous_release({"v0.4.10", "v0.4.11"}, "v0.4.10")


def test_malformed_candidate_tag_is_refused() -> None:
    with pytest.raises(TagResolutionError, match=r"is not a vX\.Y\.Z"):
        resolve_previous_release({"v0.4.10"}, "latest")
    with pytest.raises(TagResolutionError, match=r"is not a vX\.Y\.Z"):
        resolve_previous_release({"v0.4.10"}, "v0.4.10-rc")


# --------------------------------------------------------------------------
# list_git_tags
# --------------------------------------------------------------------------


def test_list_git_tags_returns_stripped_non_empty_tags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="v0.4.9\n\nv0.4.10\n", stderr=""),
    )

    assert mod.list_git_tags(tmp_path) == {"v0.4.9", "v0.4.10"}


def test_list_git_tags_rejects_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(TagResolutionError, match="is not a directory"):
        mod.list_git_tags(tmp_path / "missing")


def test_list_git_tags_fails_on_git_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=128, stdout="", stderr="fatal: not a git repository"),
    )

    with pytest.raises(TagResolutionError, match="git tag --list failed"):
        mod.list_git_tags(tmp_path)


def test_list_git_tags_wraps_os_and_timeout_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    with pytest.raises(TagResolutionError, match="could not list git tags"):
        mod.list_git_tags(tmp_path)


# --------------------------------------------------------------------------
# main(): resolution, explicit --from-tag, refusals and outputs
# --------------------------------------------------------------------------


def test_main_resolves_rc_pair_and_writes_github_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    output = tmp_path / "github-output.txt"

    rc = _main(
        monkeypatch,
        ["--to-tag", "v0.4.10-rc2", "--github-output", str(output)],
        {"v0.4.8", "v0.4.9", "v0.4.10", "v0.4.10-rc2"},
    )

    assert rc == 0
    assert output.read_text(encoding="utf-8") == "from_tag=v0.4.9\nto_tag=v0.4.10-rc2\n"
    captured = capsys.readouterr()
    assert "previous published release: v0.4.9" in captured.out
    assert "release candidate / next target: v0.4.10-rc2" in captured.out
    assert not captured.err


def test_main_weekly_shape_writes_head_as_effective_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "github-output.txt"

    rc = _main(monkeypatch, ["--github-output", str(output)], {"v0.4.9", "v0.4.10"})

    assert rc == 0
    assert output.read_text(encoding="utf-8") == "from_tag=v0.4.10\nto_tag=head\n"


def test_main_explicit_from_tag_is_used_verbatim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "github-output.txt"

    rc = _main(
        monkeypatch,
        ["--from-tag", "v0.4.8", "--to-tag", "v0.4.10-rc1", "--github-output", str(output)],
        {"v0.4.8", "v0.4.9", "v0.4.10-rc1"},
    )

    assert rc == 0
    assert output.read_text(encoding="utf-8") == "from_tag=v0.4.8\nto_tag=v0.4.10-rc1\n"


def test_main_refuses_missing_explicit_from_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    output = tmp_path / "github-output.txt"

    rc = _main(
        monkeypatch,
        ["--from-tag", "v0.4.99", "--to-tag", "v0.4.10-rc1", "--github-output", str(output)],
        {"v0.4.9", "v0.4.10-rc1"},
    )

    assert rc == 1
    assert not output.exists()
    assert "from_tag 'v0.4.99' does not exist" in capsys.readouterr().err


def test_main_refuses_missing_candidate_tag(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc = _main(monkeypatch, ["--to-tag", "v0.4.10-rc1"], {"v0.4.9"})

    assert rc == 1
    assert "candidate tag 'v0.4.10-rc1' does not exist" in capsys.readouterr().err


def test_main_allow_missing_candidate_is_the_explicit_dry_run_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "github-output.txt"

    rc = _main(
        monkeypatch,
        ["--to-tag", "v0.4.10-rc1", "--allow-missing-candidate", "--github-output", str(output)],
        {"v0.4.9"},
    )

    assert rc == 0
    assert output.read_text(encoding="utf-8") == "from_tag=v0.4.9\nto_tag=v0.4.10-rc1\n"


def test_main_refuses_malformed_candidate_tag(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc = _main(monkeypatch, ["--to-tag", "latest"], {"v0.4.9"})

    assert rc == 1
    assert "is not a vX.Y.Z or vX.Y.Z-rcN release tag" in capsys.readouterr().err


def test_main_refuses_when_no_stable_predecessor_exists(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    rc = _main(monkeypatch, ["--to-tag", "v0.4.10-rc1"], {"v0.4.10-rc1"})

    assert rc == 1
    assert "no published stable vX.Y.Z release tag exists" in capsys.readouterr().err


@pytest.mark.parametrize("to_tag", ["", "head"])
def test_require_candidate_refuses_blank_and_head(to_tag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    output = tmp_path / "github-output.txt"
    args = ["--require-candidate", "--github-output", str(output)]
    if to_tag:
        args += ["--to-tag", to_tag]

    rc = _main(monkeypatch, args, {"v0.4.9", "v0.4.10"})

    assert rc == 1
    assert not output.exists()
    assert "must supply the immutable candidate tag" in capsys.readouterr().err


def test_require_candidate_accepts_an_explicit_existing_rc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "github-output.txt"

    rc = _main(
        monkeypatch,
        ["--require-candidate", "--to-tag", "v0.4.10-rc1", "--github-output", str(output)],
        {"v0.4.9", "v0.4.10-rc1"},
    )

    assert rc == 0
    assert output.read_text(encoding="utf-8") == "from_tag=v0.4.9\nto_tag=v0.4.10-rc1\n"


def test_github_output_appends_and_preserves_existing_lines(tmp_path: Path) -> None:
    output = tmp_path / "github-output.txt"
    output.write_text("existing=1\n", encoding="utf-8")

    mod._write_github_output(output, from_tag="v0.4.9", to_tag="v0.4.10-rc1")
    mod._write_github_output(output, from_tag="v0.4.10", to_tag="head")

    assert output.read_text(encoding="utf-8") == ("existing=1\nfrom_tag=v0.4.9\nto_tag=v0.4.10-rc1\nfrom_tag=v0.4.10\nto_tag=head\n")


# --------------------------------------------------------------------------
# resolve_release_pair
# --------------------------------------------------------------------------


def test_resolve_release_pair_weekly_shape_uses_newest_stable() -> None:
    tags = {"v0.4.9", "v0.4.10", "v0.4.11-rc1"}

    assert mod.resolve_release_pair(tags, "", "") == ("v0.4.10", "head")
    assert mod.resolve_release_pair(tags, "", "head") == ("v0.4.10", "head")


def test_resolve_release_pair_explicit_from_must_exist() -> None:
    with pytest.raises(TagResolutionError, match=r"from_tag 'v0\.4\.8' does not exist"):
        mod.resolve_release_pair({"v0.4.9", "v0.4.10"}, "v0.4.8", "v0.4.10")


def test_resolve_release_pair_explicit_candidate_must_exist() -> None:
    with pytest.raises(TagResolutionError, match=r"candidate tag 'v0\.4\.10-rc1' does not exist"):
        mod.resolve_release_pair({"v0.4.9"}, "", "v0.4.10-rc1")


def test_resolve_release_pair_allows_missing_candidate_only_when_requested() -> None:
    assert mod.resolve_release_pair({"v0.4.9"}, "", "v0.4.10-rc1", allow_missing_candidate=True) == ("v0.4.9", "v0.4.10-rc1")


def test_resolve_release_pair_allows_non_release_candidate_with_explicit_from() -> None:
    assert mod.resolve_release_pair({"v0.4.10"}, "v0.4.10", "2ed0f87") == ("v0.4.10", "2ed0f87")


def test_resolve_release_pair_refuses_non_release_candidate_without_explicit_from() -> None:
    with pytest.raises(TagResolutionError, match=r"not a vX\.Y\.Z or vX\.Y\.Z-rcN release tag"):
        mod.resolve_release_pair({"v0.4.10"}, "", "2ed0f87")


def test_resolve_release_pair_keeps_explicit_pair() -> None:
    assert mod.resolve_release_pair({"v0.4.8", "v0.4.9", "v0.4.10"}, "v0.4.8", "v0.4.10") == ("v0.4.8", "v0.4.10")
