"""Tests for the egress mediator entrypoint wrapper (FAR-3369)."""

from __future__ import annotations

import base64
import os
import runpy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from farna.core import egress_mediator_entrypoint as entrypoint_module
from farna.core.egress_broker import (
    EGRESS_AUDIENCE_GENERAL,
    EGRESS_AUDIENCE_MODEL,
    EGRESS_TOKEN_KEY_ENV,
    EGRESS_TOKEN_KEY_OLD_ENV,
    EGRESS_TOKEN_KEY_PURPOSE_GENERAL,
    EGRESS_TOKEN_KEY_PURPOSE_MODEL,
    SEALED_EGRESS_OUTBOUND,
    EgressBrokerUnavailableError,
    EgressTokenBroker,
    EgressTokenDeniedError,
    SealedEgressPolicy,
    derive_egress_token_key,
)
from farna.fernet_key import canonicalise_fernet_key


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


def test_prepare_mediator_env_without_any_keys_is_refused() -> None:
    with pytest.raises(ValueError, match="FERNET_KEY or FARNA_CONTROL_EGRESS_TOKEN_KEY is required"):
        entrypoint_module.prepare_mediator_env({"PATH": "/usr/bin"})


def test_openssl_style_plus_and_slash_key_crosses_entrypoint_and_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_key = base64.b64encode(bytes([0xFB, 0xFF] * 16)).decode("ascii")
    assert "+" in raw_key
    assert "/" in raw_key
    assert raw_key.endswith("=")
    canonical_key = canonicalise_fernet_key(raw_key)
    assert canonical_key != raw_key
    env = entrypoint_module.prepare_mediator_env({"FERNET_KEY": raw_key, "PATH": "/usr/bin"})
    assert env[EGRESS_TOKEN_KEY_ENV] == derive_egress_token_key(
        raw_key,
        purpose=EGRESS_TOKEN_KEY_PURPOSE_GENERAL,
    )
    assert env[EGRESS_TOKEN_KEY_ENV] == derive_egress_token_key(
        canonical_key,
        purpose=EGRESS_TOKEN_KEY_PURPOSE_GENERAL,
    )
    assert "FERNET_KEY" not in env

    monkeypatch.setenv(EGRESS_TOKEN_KEY_ENV, env[EGRESS_TOKEN_KEY_ENV])
    mediator_broker = EgressTokenBroker()
    mediator_broker.assert_signing_key_available()
    monkeypatch.delenv(EGRESS_TOKEN_KEY_ENV, raising=False)
    with patch(
        "farna.settings.get_settings",
        return_value=SimpleNamespace(fernet_key=canonical_key, fernet_key_old=""),
    ):
        control_broker = EgressTokenBroker()
        general_token = control_broker.mint_token(
            run_id="22222222-2222-2222-2222-222222222222",
            audience=EGRESS_AUDIENCE_GENERAL,
            egress_policy=SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND),
        )
        model_token = control_broker.mint_token(
            run_id="22222222-2222-2222-2222-222222222222",
            audience=EGRESS_AUDIENCE_MODEL,
            host_credentials={"OPENCODE_API_KEY": "provider-secret"},
        )
    claims = mediator_broker.verify_token(
        general_token.token,
        run_id="22222222-2222-2222-2222-222222222222",
        audience=EGRESS_AUDIENCE_GENERAL,
    )
    assert claims.audience == EGRESS_AUDIENCE_GENERAL
    with pytest.raises(EgressTokenDeniedError):
        mediator_broker.verify_token(
            model_token.token,
            run_id="22222222-2222-2222-2222-222222222222",
            audience=EGRESS_AUDIENCE_GENERAL,
        )
    with pytest.raises(EgressBrokerUnavailableError):
        mediator_broker.mint_token(
            run_id="22222222-2222-2222-2222-222222222222",
            audience=EGRESS_AUDIENCE_MODEL,
        )


def test_mediator_env_contains_only_general_key_not_model_or_master() -> None:
    master = base64.b64encode(bytes([0xFB, 0xFF] * 16)).decode("ascii")
    env = entrypoint_module.prepare_mediator_env({"FERNET_KEY": master, "FERNET_KEY_OLD": master})
    model_key = derive_egress_token_key(master, purpose=EGRESS_TOKEN_KEY_PURPOSE_MODEL)
    general_key = derive_egress_token_key(master, purpose=EGRESS_TOKEN_KEY_PURPOSE_GENERAL)
    assert env[EGRESS_TOKEN_KEY_ENV] == general_key
    assert env[EGRESS_TOKEN_KEY_OLD_ENV] == general_key
    assert model_key not in env.values()
    assert "FERNET_KEY" not in env
    assert "FERNET_KEY_OLD" not in env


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
