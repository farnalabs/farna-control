"""Adapter tests for .github/scripts/batch_source_cleanup.py (FAR-3472).

The durable-manifest closure behaviour lives in ``batch_promotion.py`` and is
tested in ``test_batch_promotion.py``. This module covers the workflow entry
point: argument parsing, forwarding to the promotion closure, emitted GitHub
outputs and fail-closed error reporting.
"""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def _load(script_name: str) -> Any:
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / script_name
        if script_path.exists():
            break
    else:
        raise RuntimeError(f"Could not find .github/scripts/{script_name}")
    module_name = script_name.removesuffix(".py").replace("-", "_")
    loader = SourceFileLoader(module_name, str(script_path))
    module = module_from_spec(spec_from_loader(module_name, loader))
    loader.exec_module(module)
    return module


cleanup = _load("batch_source_cleanup.py")


class _PromotionError(Exception):
    pass


def _fake_promotion(result: dict[str, Any] | None = None, error: Exception | None = None) -> tuple[Any, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    promotion = SimpleNamespace(
        BatchPromotionError=_PromotionError,
        batch_state=SimpleNamespace(BatchStateError=_PromotionError),
    )

    def close_landed_source_prs(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if error is not None:
            raise error
        return result or {
            "closed_prs": [101],
            "preserved_prs": [{"number": 102, "reason": "newer commits"}],
            "deleted_branches": ["feature/one"],
            "state_ref": "abc123",
        }

    promotion.close_landed_source_prs = close_landed_source_prs
    return promotion, calls


def _args(tmp_path: Path) -> list[str]:
    return [
        "--state",
        str(tmp_path / "state.json"),
        "--ref-file",
        str(tmp_path / "state.ref"),
        "--repo-root",
        str(tmp_path),
        "--remote",
        "origin",
        "--state-branch",
        "merge-train-state",
        "--path-in-branch",
        "batch_state.json",
        "--batch-id",
        "merge-train-1",
        "--repo",
        "owner/name",
        "--github-output",
        str(tmp_path / "out.txt"),
    ]


def test_main_forwards_to_promotion_closure_and_writes_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    promotion, calls = _fake_promotion()
    monkeypatch.setattr(cleanup, "_load_promotion", lambda: promotion)
    assert cleanup.main(_args(tmp_path)) == 0
    assert len(calls) == 1
    assert calls[0]["batch_id"] == "merge-train-1"
    assert calls[0]["repo"] == "owner/name"
    assert calls[0]["state_path"] == str(tmp_path / "state.json")
    assert calls[0]["ref_path"] == str(tmp_path / "state.ref")
    assert calls[0]["remote"] == "origin"
    assert calls[0]["state_branch"] == "merge-train-state"
    assert calls[0]["path_in_branch"] == "batch_state.json"
    outputs = (tmp_path / "out.txt").read_text(encoding="utf-8")
    assert "closed_prs=101" in outputs
    assert "preserved_prs=102" in outputs
    assert "deleted_branches=feature/one" in outputs
    assert "state_ref=abc123" in outputs
    assert "closed 1 landed source PR(s)" in capsys.readouterr().out


def test_main_fails_closed_with_the_closure_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    promotion, _calls = _fake_promotion(error=_PromotionError("refusing source closure"))
    monkeypatch.setattr(cleanup, "_load_promotion", lambda: promotion)
    assert cleanup.main(_args(tmp_path)) == 1
    captured = capsys.readouterr()
    assert "::error::batch_source_cleanup: refusing source closure" in captured.err
    assert not (tmp_path / "out.txt").exists()


def test_main_requires_the_durable_state_arguments() -> None:
    with pytest.raises(SystemExit) as excinfo:
        cleanup.main(["--repo", "owner/name", "--batch-id", "merge-train-1"])
    assert excinfo.value.code == 2
