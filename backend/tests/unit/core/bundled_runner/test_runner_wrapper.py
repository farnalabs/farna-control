from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from farna.core.bundled_runner.runner_wrapper import RunnerManifest, WrapperError, _runtime_env


def _manifest(tmp_path: Path, **overrides: object) -> Path:
    payload: dict[str, object] = {
        "schema_version": 1,
        "agent_version_id": "version-1",
        "expected_bundle_digest": "a" * 64,
        "harness": "opencodev1",
        "persona": "builder",
        "model": "deepseek",
        "prompt_path": "/home/user/prompt.md",
        "source": "local",
    }
    payload.update(overrides)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_manifest_contract_loads_all_runner_fields(tmp_path: Path) -> None:
    manifest = RunnerManifest.load(_manifest(tmp_path))

    assert manifest.agent_version_id == "version-1"
    assert manifest.expected_bundle_digest == "a" * 64
    assert manifest.prompt_path == "/home/user/prompt.md"


def test_manifest_rejects_missing_fields(tmp_path: Path) -> None:
    path = _manifest(tmp_path)
    payload = json.loads(path.read_text())
    del payload["persona"]
    path.write_text(json.dumps(payload))

    with pytest.raises(WrapperError, match="missing fields"):
        RunnerManifest.load(path)


def test_harness_environment_strips_fetch_only_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_AGENT_BUNDLE_TOKEN", "secret")
    monkeypatch.setenv("FARNA_CONTROL_URL", "https://control.example")
    monkeypatch.setenv("KEEP_ME", "yes")

    env = _runtime_env(fetch=False)

    assert env["KEEP_ME"] == "yes"
    assert "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" not in env
    assert "FARNA_CONTROL_URL" not in env


def test_wrapper_missing_runtime_writes_typed_error_without_output(tmp_path: Path) -> None:
    manifest = _manifest(tmp_path, source="farna-control")
    command = tmp_path / "command.sh"
    command.write_text("printf done")
    error_path = tmp_path / "error.json"
    env = dict(os.environ, FARNA_BOOTSTRAP_ERROR_PATH=str(error_path))
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "farna.core.bundled_runner.runner_wrapper", "--manifest", str(manifest), "--command-file", str(command)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 78
    assert json.loads(error_path.read_text())["error_code"] == "bootstrap.token_missing"
    assert not (tmp_path / "output.json").exists()
