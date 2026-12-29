"""Tests for the egress mediator entrypoint wrapper (FAR-3369)."""

from __future__ import annotations

import os
import runpy
from pathlib import Path
from typing import Any

import pytest

from farna.core import egress_mediator_entrypoint as entrypoint_module
from farna.core.egress_broker import (
    EGRESS_TOKEN_KEY_ENV,
    EGRESS_TOKEN_KEY_OLD_ENV,
    derive_egress_token_key,
)


def test_prepare_mediator_env_derives_token_keys_and_strips_the_master_key() -> None:
    env = entrypoint_module.prepare_mediator_env(
        {
            "FERNET_KEY": "master-key",
            "FERNET_KEY_OLD": "old-master-key",
            "PATH": "/usr/bin",
        }
    )

    assert env[EGRESS_TOKEN_KEY_ENV] == derive_egress_token_key("master-key")
    assert env[EGRESS_TOKEN_KEY_OLD_ENV] == derive_egress_token_key("old-master-key")
    assert "FERNET_KEY" not in env
    assert "FERNET_KEY_OLD" not in env
    assert env["PATH"] == "/usr/bin"


def test_prepare_mediator_env_keeps_an_already_supplied_token_key() -> None:
    env = entrypoint_module.prepare_mediator_env(
        {
            EGRESS_TOKEN_KEY_ENV: "supplied-derived-key",
            EGRESS_TOKEN_KEY_OLD_ENV: "supplied-old-derived-key",
            "FERNET_KEY": "ignored-master-key",
        }
    )

    assert env[EGRESS_TOKEN_KEY_ENV] == "supplied-derived-key"
    assert env[EGRESS_TOKEN_KEY_OLD_ENV] == "supplied-old-derived-key"
    assert "FERNET_KEY" not in env


def test_prepare_mediator_env_without_any_keys_strips_nothing_extra() -> None:
    env = entrypoint_module.prepare_mediator_env({"PATH": "/usr/bin"})

    assert env == {"PATH": "/usr/bin"}


def test_module_main_runs_the_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    def _execve(_executable: str, _argv: list[str], _env: dict[str, str]) -> None:
        raise RuntimeError("module main")

    monkeypatch.setattr(os, "execve", _execve)

    with pytest.raises(RuntimeError, match="module main"):
        runpy.run_path(str(Path(entrypoint_module.__file__)), run_name="__main__")


def test_main_execs_the_mediator_without_the_master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _execve(executable: str, argv: list[str], env: dict[str, str]) -> None:
        captured["executable"] = executable
        captured["argv"] = argv
        captured["env"] = env
        raise RuntimeError("exec attempted")

    monkeypatch.setenv("FERNET_KEY", "master-key")
    monkeypatch.setattr(os, "execve", _execve)

    with pytest.raises(RuntimeError, match="exec attempted"):
        entrypoint_module.main()

    assert captured["argv"] == [entrypoint_module.sys.executable, "-B", "-m", "farna.core.egress_mediator"]
    assert EGRESS_TOKEN_KEY_ENV in captured["env"]
    assert "FERNET_KEY" not in captured["env"]
