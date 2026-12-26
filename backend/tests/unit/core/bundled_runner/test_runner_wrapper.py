from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from farna.core.agent_bundle_grants import AgentBundleGrantError, resolve_agent_bundle_control_url
from farna.core.bundled_runner.runner_wrapper import (
    PROVENANCE_FILE,
    RunnerManifest,
    WrapperError,
    _runtime_env,
)

_WRAPPER_PATH = Path(__file__).parents[4] / "src" / "farna" / "core" / "bundled_runner" / "runner_wrapper.py"


def _bundle_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schemaVersion": 1,
        "agentId": "agent-1",
        "agentVersionId": "version-1",
        "harness": "opencodev1",
        "personaId": "builder",
        "modelId": "deepseek",
        "files": [
            {"path": "config.jsonc", "content": '{"schemaVersion":1}\n'},
            {"path": "personas/builder.yaml", "content": "kind: persona\nid: builder\n"},
        ],
    }
    payload.update(overrides)
    return payload


def _bundle_bytes(payload: dict[str, object] | None = None) -> tuple[bytes, str]:
    raw = json.dumps(payload or _bundle_payload(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return raw, hashlib.sha256(raw).hexdigest()


def _manifest_payload(**overrides: object) -> dict[str, object]:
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
    return payload


def _manifest(tmp_path: Path, **overrides: object) -> Path:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(_manifest_payload(**overrides)), encoding="utf-8")
    return path


def _fake_bootstrapper(tmp_path: Path, *, fail_code: str | None = None) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "farna-bootstrapper"
    failure = "    pass\n"
    if fail_code:
        failure = f"    sys.stderr.write({json.dumps(fail_code + ' bad bundle\\n')})\n    sys.exit(6)\n"
    script.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys
if "--version" in sys.argv:
    print("farna-bootstrapper 0.5.1 (renderer rulesync 0.0.0)")
    raise SystemExit(0)
if {bool(fail_code)!r}:
{failure}pathlib.Path("fake-bootstrapper.json").write_text(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}))
pathlib.Path("opencode.jsonc").write_text('{{"mcp":{{}}}}\\n')
pathlib.Path(".opencode").mkdir(exist_ok=True)
pathlib.Path(".opencode/skills").mkdir(exist_ok=True)
pathlib.Path(".farna/lock.json").write_text('{{"lock":1}}\\n')
print("generated")
""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bindir


def _env(tmp_path: Path, bindir: Path | None, **extra: str) -> dict[str, str]:
    base = {
        "PATH": f"{bindir}:/usr/bin:/bin" if bindir is not None else "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FARNA_BOOTSTRAP_ERROR_PATH": str(tmp_path / "bootstrap-error.json"),
    }
    base.update(extra)
    return base


def _run_wrapper(
    tmp_path: Path,
    manifest: Path,
    command_text: str,
    *,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    command = tmp_path / "command.sh"
    command.write_text(command_text, encoding="utf-8")
    argv = [sys.executable, str(_WRAPPER_PATH), "--manifest", str(manifest), "--command-file", str(command)]
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603 - fixed wrapper path and test inputs


def _remote_setup(tmp_path: Path, *, digest: str | None = None) -> tuple[Path, Path, bytes]:
    raw, actual_digest = _bundle_bytes()
    bundle_path = tmp_path / "staged-bundle.json"
    bundle_path.write_bytes(raw)
    manifest = _manifest(tmp_path, expected_bundle_digest=digest or actual_digest, source="farna-control")
    return manifest, bundle_path, raw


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


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.2",
        "127.255.255.254",
        "127.1",
        "2130706433",
        "0x7f000001",
        "::1",
        "localhost",
        "localhost.",
        "0.0.0.0",  # noqa: S104 - host input under test, not a bind address
        "::",
        "::ffff:127.0.0.1",
    ],
    ids=[
        "canonical-ipv4",
        "ipv4-low",
        "ipv4-high",
        "short-ipv4",
        "decimal-ipv4",
        "hex-ipv4",
        "ipv6-loopback",
        "localhost",
        "localhost-fqdn",
        "ipv4-unspecified",
        "ipv6-unspecified",
        "ipv4-mapped-loopback",
    ],
)
@pytest.mark.parametrize("provider", ["e2b", "kubernetes"], ids=["e2b", "kubernetes"])
def test_loopback_variants_are_rejected_for_container_providers(
    host: str,
    provider: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import farna.settings as settings

    bracketed = f"[{host}]" if ":" in host else host
    monkeypatch.setattr(
        settings,
        "get_settings",
        lambda: SimpleNamespace(agent_bundle_control_url=f"http://{bracketed}:8000", egress_broker_url="", public_url="http://localhost:8000"),
    )
    with pytest.raises(AgentBundleGrantError, match="unreachable"):
        resolve_agent_bundle_control_url(provider)


def test_loopback_variants_rewrite_for_docker_and_local(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import farna.settings as settings

    monkeypatch.setattr(
        settings,
        "get_settings",
        lambda: SimpleNamespace(agent_bundle_control_url="http://127.0.0.2:8000", egress_broker_url="", public_url="http://localhost:8000"),
    )
    assert resolve_agent_bundle_control_url("runner_docker") == "http://host.docker.internal:8000"
    assert resolve_agent_bundle_control_url("local") == "http://127.0.0.2:8000"


def test_wrapper_remote_token_is_not_in_harness_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_AGENT_BUNDLE_TOKEN", "secret")
    monkeypatch.setenv("FARNA_CONTROL_URL", "https://control.example")
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", "/tmp/error.json")
    assert "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" not in _runtime_env(fetch=False)
    assert "FARNA_CONTROL_URL" not in _runtime_env(fetch=False)
    assert "FARNA_BOOTSTRAP_ERROR_PATH" not in _runtime_env(fetch=False)


def test_harness_environment_strips_fetch_only_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_AGENT_BUNDLE_TOKEN", "secret")
    monkeypatch.setenv("FARNA_CONTROL_URL", "https://control.example")
    monkeypatch.setenv("KEEP_ME", "yes")

    env = _runtime_env(fetch=False)

    assert env["KEEP_ME"] == "yes"
    assert "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" not in env
    assert "FARNA_CONTROL_URL" not in env


def test_wrapper_has_executable_shebang() -> None:
    assert _WRAPPER_PATH.read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/env python3"
    assert os.access(_WRAPPER_PATH, os.X_OK)


def test_wrapper_remote_run_materialises_bundle_runs_bootstrapper_and_strips_fetch_env(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    manifest, bundle_path, _raw = _remote_setup(tmp_path)
    harness_log = tmp_path / "harness.json"
    error_path = tmp_path / "bootstrap-error.json"
    token = "abg_secret_wrapper_token_value"
    env = _env(
        tmp_path,
        bindir,
        FARNA_CONTROL_AGENT_BUNDLE_PATH=str(bundle_path),
        FARNA_CONTROL_AGENT_BUNDLE_TOKEN=token,
        FARNA_CONTROL_URL="https://control.example",
    )

    completed = _run_wrapper(
        tmp_path,
        manifest,
        f'{sys.executable} -c "import json,os,pathlib; pathlib.Path({str(harness_log)!r}).write_text(json.dumps(dict(os.environ)))"',
        env=env,
    )

    assert completed.returncode == 0, completed.stderr
    assert not error_path.exists()
    profile = tmp_path / "profile"
    run = json.loads((profile / "fake-bootstrapper.json").read_text(encoding="utf-8"))
    assert run["cwd"] == str(profile)
    assert run["argv"][:1] == ["generate"]
    assert "--source" in run["argv"]
    assert run["argv"][run["argv"].index("--source") + 1] == "local"
    assert "--persona" in run["argv"]
    assert run["argv"][run["argv"].index("--persona") + 1] == "builder"
    assert "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" not in run["env"]
    assert "FARNA_CONTROL_URL" not in run["env"]
    assert token not in json.dumps(run)
    assert json.loads((profile / ".farna" / "config.jsonc").read_text(encoding="utf-8"))["schemaVersion"] == 1
    assert (profile / "opencode.jsonc").is_file()
    harness_env = json.loads(harness_log.read_text(encoding="utf-8"))
    assert "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" not in harness_env
    assert "FARNA_CONTROL_URL" not in harness_env
    assert harness_env["OPENCODE_CONFIG"] == str(profile / "opencode.jsonc")
    assert harness_env["OPENCODE_CONFIG_DIR"] == str(profile / ".opencode")
    assert harness_env["FARNA_AGENT_PERSONA"] == "builder"
    assert harness_env["FARNA_BOOTSTRAP_PROFILE"] == str(profile)
    provenance = json.loads((profile / PROVENANCE_FILE).read_text(encoding="utf-8"))
    assert provenance["agent_version_id"] == "version-1"
    assert provenance["bundle_digest"] == hashlib.sha256(_bundle_bytes()[0]).hexdigest()
    assert provenance["bootstrapper_version"] == "0.5.1"
    assert provenance["outcome"] == "ok"
    assert token not in json.dumps(provenance)


def test_wrapper_digest_tamper_fails_before_bootstrapper_or_harness(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    manifest, bundle_path, raw = _remote_setup(tmp_path, digest="0" * 64)
    harness_log = tmp_path / "harness.json"
    error_path = tmp_path / "bootstrap-error.json"
    env = _env(tmp_path, bindir, FARNA_CONTROL_AGENT_BUNDLE_PATH=str(bundle_path))

    completed = _run_wrapper(tmp_path, manifest, f"echo ran > {harness_log}", env=env)

    assert completed.returncode == 78
    payload = json.loads(error_path.read_text(encoding="utf-8"))
    assert payload["error_code"] == "bootstrap.digest_mismatch"
    assert not harness_log.exists()
    assert not (manifest.parent / "profile").exists()
    assert raw not in error_path.read_bytes()


def test_wrapper_unsafe_bundle_path_is_rejected(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    payload = _bundle_payload(files=[{"path": "../escape.yaml", "content": "x"}])
    raw, digest = _bundle_bytes(payload)
    bundle_path = tmp_path / "staged-bundle.json"
    bundle_path.write_bytes(raw)
    manifest = _manifest(tmp_path, expected_bundle_digest=digest, source="farna-control")
    error_path = tmp_path / "bootstrap-error.json"
    env = _env(tmp_path, bindir, FARNA_CONTROL_AGENT_BUNDLE_PATH=str(bundle_path))

    completed = _run_wrapper(tmp_path, manifest, "true", env=env)

    assert completed.returncode == 78
    assert json.loads(error_path.read_text(encoding="utf-8"))["error_code"] == "agent_bundle.invalid"
    assert not (tmp_path / "escape.yaml").exists()


def test_wrapper_failure_then_success_clears_stale_error_in_same_workspace(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    manifest, bundle_path, raw = _remote_setup(tmp_path, digest="0" * 64)
    error_path = tmp_path / "bootstrap-error.json"
    marker = tmp_path / "harness-ran.txt"
    env = _env(tmp_path, bindir, FARNA_CONTROL_AGENT_BUNDLE_PATH=str(bundle_path))
    command = f"echo ran > {marker}"

    failed = _run_wrapper(tmp_path, manifest, command, env=env)

    assert failed.returncode == 78
    assert json.loads(error_path.read_text(encoding="utf-8"))["error_code"] == "bootstrap.digest_mismatch"
    assert not marker.exists()

    _manifest(tmp_path, expected_bundle_digest=hashlib.sha256(raw).hexdigest(), source="farna-control")
    succeeded = _run_wrapper(tmp_path, manifest, command, env=env)

    assert succeeded.returncode == 0, succeeded.stderr
    assert marker.read_text(encoding="utf-8").strip() == "ran"
    assert not error_path.exists()


def test_wrapper_missing_runtime_and_missing_staged_bundle_fail_closed(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    manifest, bundle_path, _raw = _remote_setup(tmp_path)
    error_path = tmp_path / "bootstrap-error.json"
    env = _env(tmp_path, bindir, FARNA_CONTROL_AGENT_BUNDLE_PATH=str(bundle_path))
    env["PATH"] = "/nonexistent"

    completed = _run_wrapper(tmp_path, manifest, "true", env=env)

    assert completed.returncode == 78
    payload = json.loads(error_path.read_text(encoding="utf-8"))
    assert payload["error_code"] == "bootstrap.runtime_missing"
    assert not (tmp_path / "profile").exists()

    error_path.unlink()
    env = _env(tmp_path, bindir)
    completed = _run_wrapper(tmp_path, manifest, "true", env=env)
    assert completed.returncode == 78
    assert json.loads(error_path.read_text(encoding="utf-8"))["error_code"] == "agent_bundle.invalid"


@pytest.mark.parametrize(
    ("f_code", "expected_code"),
    [
        ("F016_SOURCE_DIGEST_MISMATCH", "bootstrap.digest_mismatch"),
        ("F010_RENDERER_MISMATCH", "bootstrap.compile_failed"),
        ("F007_DRIFT", "bootstrap.path_collision"),
        ("F999_UNKNOWN", "bootstrap.compile_failed"),
    ],
)
def test_wrapper_maps_bootstrapper_diagnostic_codes(tmp_path: Path, f_code: str, expected_code: str) -> None:
    bindir = _fake_bootstrapper(tmp_path, fail_code=f_code)
    manifest, bundle_path, _raw = _remote_setup(tmp_path)
    error_path = tmp_path / "bootstrap-error.json"
    env = _env(tmp_path, bindir, FARNA_CONTROL_AGENT_BUNDLE_PATH=str(bundle_path))

    completed = _run_wrapper(tmp_path, manifest, "true", env=env)

    assert completed.returncode == 78
    assert json.loads(error_path.read_text(encoding="utf-8"))["error_code"] == expected_code


def test_wrapper_missing_command_file_fails_typed(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    manifest = _manifest(tmp_path, source="local")
    error_path = tmp_path / "bootstrap-error.json"
    env = _env(tmp_path, bindir)
    completed = subprocess.run(  # noqa: S603 - fixed wrapper path and test inputs
        [sys.executable, str(_WRAPPER_PATH), "--manifest", str(manifest), "--command-file", str(tmp_path / "missing.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 78
    assert json.loads(error_path.read_text(encoding="utf-8"))["error_code"] == "bootstrap.command_missing"


def test_wrapper_local_source_runs_from_workspace_and_is_executable(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    (tmp_path / "repo" / ".farna").mkdir(parents=True)
    (tmp_path / "repo" / ".farna" / "config.jsonc").write_text('{"schemaVersion":1}\n', encoding="utf-8")
    manifest = _manifest(tmp_path / "repo", source="local")
    error_path = tmp_path / "bootstrap-error.json"
    env = _env(tmp_path, bindir, FARNA_BOOTSTRAP_ERROR_PATH=str(error_path))
    command = tmp_path / "repo" / "command.sh"
    command.write_text("echo local-ok", encoding="utf-8")
    completed = subprocess.run(  # noqa: S603 - fixed wrapper path and test inputs
        [str(_WRAPPER_PATH), "--manifest", str(manifest), "--command-file", str(command)],
        cwd=tmp_path / "repo",
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert "local-ok" in completed.stdout
    assert not error_path.exists()


def test_wrapper_preflight_reports_runtime_and_fails_when_missing(tmp_path: Path) -> None:
    bindir = _fake_bootstrapper(tmp_path)
    env = _env(tmp_path, bindir)
    completed = subprocess.run(  # noqa: S603 - fixed wrapper path and test inputs
        [sys.executable, str(_WRAPPER_PATH), "--preflight"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report["wrapper_present"] is True
    assert report["bootstrapper_present"] is True
    assert report["bootstrapper_version"] == "0.5.1"
    assert report["supported_targets"] == ["opencodev1"]
    assert report["bootstrapper_compatible"] is True

    env["PATH"] = "/nonexistent"
    missing = subprocess.run(  # noqa: S603 - fixed wrapper path and test inputs
        [sys.executable, str(_WRAPPER_PATH), "--preflight"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert missing.returncode == 78
    assert json.loads(missing.stdout)["bootstrapper_present"] is False
    assert json.loads((tmp_path / "bootstrap-error.json").read_text(encoding="utf-8"))["error_code"] == "bootstrap.runtime_missing"
