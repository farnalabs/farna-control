"""In-process branch coverage for the runner bootstrap wrapper (FAR-3522)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.core.bundled_runner import runner_wrapper as rw
from farna.core.bundled_runner.runner_wrapper import RunnerManifest, WrapperError


def _manifest(**overrides: object) -> RunnerManifest:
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
    return RunnerManifest(**payload)


def _write_manifest(tmp_path: Path, **overrides: object) -> Path:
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


def _bundle(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schemaVersion": 1,
        "agentId": "agent-1",
        "agentVersionId": "version-1",
        "harness": "opencodev1",
        "personaId": "builder",
        "modelId": "deepseek",
        "files": [
            {"path": "config.jsonc", "content": "{}\n"},
            {"path": "personas/builder.yaml", "content": "kind: persona\n"},
        ],
    }
    payload.update(overrides)
    return payload


def _raw(payload: object | None = None) -> tuple[bytes, str]:
    raw = json.dumps(_bundle() if payload is None else payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return raw, hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"schema_version": 2}, "unsupported schema_version"),
        ({"expected_bundle_digest": "short"}, "lowercase SHA-256"),
        ({"source": "bogus"}, "unsupported source"),
    ],
    ids=["bad-schema-version", "bad-digest", "bad-source"],
)
def test_manifest_load_rejects_bad_shapes(tmp_path: Path, overrides: dict[str, object], match: str) -> None:
    path = _write_manifest(tmp_path, **overrides)
    with pytest.raises(WrapperError, match=match):
        RunnerManifest.load(path)


def test_manifest_load_rejects_non_object_and_missing_fields(tmp_path: Path) -> None:
    not_object = tmp_path / "not-object.json"
    not_object.write_text("[]", encoding="utf-8")
    with pytest.raises(WrapperError, match="manifest must be an object"):
        RunnerManifest.load(not_object)
    missing = tmp_path / "missing.json"
    missing.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
    with pytest.raises(WrapperError, match="missing fields"):
        RunnerManifest.load(missing)


def test_manifest_load_rejects_empty_text_fields(tmp_path: Path) -> None:
    path = _write_manifest(tmp_path, persona=" ")
    with pytest.raises(WrapperError, match="persona must be a non-empty string"):
        RunnerManifest.load(path)


def test_build_manifest_payload_and_command_contract() -> None:
    payload = rw.build_manifest_payload(
        agent_version_id=1,  # type: ignore[arg-type] - coercion is the contract
        expected_bundle_digest="b" * 64,
        harness="opencodev1",
        persona="builder",
        model="m",
        prompt_path="/home/user/prompt.md",
        source="farna-control",
    )
    assert payload["agent_version_id"] == "1"
    assert payload["expected_bundle_digest"] == "b" * 64
    assert payload["source"] == "farna-control"
    assert rw.runner_wrapper_command() == "/usr/local/bin/farna-runner-wrapper --manifest /home/user/.farna/runner-manifest.json --command-file /home/user/.farna/harness-command.sh"


def test_text_rejects_non_string_and_accepts_string() -> None:
    assert rw._text("ok", "field") == "ok"
    with pytest.raises(WrapperError, match="field must be a non-empty string"):
        rw._text(5, "field")


def test_redact_masks_abg_pattern_and_env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_AGENT_BUNDLE_TOKEN", "secret-token")
    redacted = rw._redact("prefix secret-token and abg_" + "a" * 32)
    assert "secret-token" not in redacted
    assert "abg_" + "a" * 32 not in redacted
    assert "[redacted]" in redacted


def test_redact_without_env_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_AGENT_BUNDLE_TOKEN", raising=False)
    assert rw._redact("plain") == "plain"


def test_error_path_defaults_and_clear_error_removes_stale_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_BOOTSTRAP_ERROR_PATH", raising=False)
    assert rw._error_path() == Path(rw.ERROR_FILE)

    error_path = tmp_path / "bootstrap-error.json"
    error_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(error_path))
    rw._clear_error()
    assert not error_path.exists()
    rw._clear_error()

    directory_path = tmp_path / "as-dir"
    directory_path.mkdir()
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(directory_path))
    with pytest.raises(WrapperError, match="could not clear stale error envelope"):
        rw._clear_error()


def test_write_error_writes_envelope_and_reports_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    error_path = tmp_path / "errors" / "bootstrap-error.json"
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(error_path))
    rw._write_error(WrapperError("bootstrap.digest_mismatch", "bad abg_" + "x" * 32))
    payload = json.loads(error_path.read_text(encoding="utf-8"))
    assert payload["error_code"] == "bootstrap.digest_mismatch"
    assert "abg_" + "x" * 32 not in payload["detail"]
    assert "farna-runner-wrapper: bootstrap.digest_mismatch" in capsys.readouterr().err

    directory_path = tmp_path / "as-dir"
    directory_path.mkdir()
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(directory_path))
    rw._write_error(WrapperError("bootstrap.wrapper_failed", "detail"))
    assert "could not write error file" in capsys.readouterr().err


def test_bootstrapper_env_allowlist_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rw.os, "environ", {"PATH": "/custom", "LANG": "C", "SECRET": "LEAK"})
    env = rw._bootstrapper_env()
    assert env == {"PATH": "/custom", "LANG": "C", "HOME": "/home/user"}

    monkeypatch.setattr(rw.os, "environ", {})
    defaults = rw._bootstrapper_env()
    assert defaults["PATH"] == "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    assert defaults["HOME"] == "/home/user"


def test_runtime_env_fetch_and_no_fetch_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rw.os,
        "environ",
        {
            "KEEP": "yes",
            "FARNA_CONTROL_URL": "https://control",
            "FARNA_CONTROL_AGENT_BUNDLE_TOKEN": "",
        },
    )
    assert rw._runtime_env(fetch=False) == {"KEEP": "yes"}
    fetched = rw._runtime_env(fetch=True)
    assert fetched["KEEP"] == "yes"
    assert fetched["FARNA_CONTROL_URL"] == "https://control"
    assert "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" not in fetched


def test_probe_bootstrapper_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rw.shutil, "which", lambda _name: None)
    assert rw._probe_bootstrapper() == (None, None)

    monkeypatch.setattr(rw.shutil, "which", lambda _name: "/bin/fb")
    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert rw._probe_bootstrapper() == (None, None)

    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""))
    assert rw._probe_bootstrapper() == (None, None)

    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="farna-bootstrapper 0.5.1", stderr=""))
    assert rw._probe_bootstrapper() == ("/bin/fb", "0.5.1")

    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="no version", stderr=""))
    assert rw._probe_bootstrapper() == ("/bin/fb", None)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("farna-bootstrapper 0.5.1", "0.5.1"),
        ("version 12.34.56 build", "12.34.56"),
        ("1234.5.6", "1234.5.6"),
        ("abc0.5.1def", "0.5.1"),
        ("farna-bootstrapper 0.5", None),
        ("1.2.3.4", "1.2.3"),
        ("1.2.x3.4.5", "3.4.5"),
        ("version 1.2 then 7.8.9", "7.8.9"),
    ],
    ids=["plain", "embedded", "leading-digits", "adjacent-text", "incomplete", "extra-segment", "failed-candidate", "second-candidate"],
)
def test_probe_bootstrapper_extracts_version_boundaries(monkeypatch: pytest.MonkeyPatch, output: str, expected: str | None) -> None:
    monkeypatch.setattr(rw.shutil, "which", lambda _name: "/bin/fb")
    monkeypatch.setattr(
        rw.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=output, stderr=""),
    )
    assert rw._probe_bootstrapper() == ("/bin/fb", expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1.2.3.4", "1.2.3"),
        ("1.2.3", "1.2.3"),
        ("1.2.3.", "1.2.3"),
        ("99.88.77", "99.88.77"),
        ("1.2.x3.4.5", "3.4.5"),
        ("1.2 7.8.9", "7.8.9"),
        ("12..3.4.5", "3.4.5"),
        ("1.2", None),
        ("1.2.", None),
        ("1.2.3x", "1.2.3"),
        ("", None),
        ("no digits", None),
        ("1234", None),
    ],
    ids=[
        "extra-segment",
        "canonical",
        "trailing-dot",
        "two-digit-segments",
        "failed-third-segment",
        "incomplete-then-valid",
        "empty-segment",
        "short-version",
        "trailing-dot-short",
        "trailing-text",
        "empty",
        "no-digits",
        "single-run",
    ],
)
def test_extract_bootstrapper_version_scans_without_regex(text: str, expected: str | None) -> None:
    assert rw._extract_bootstrapper_version(text) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", (1, 0, 0)), ("1.2", (1, 2, 0)), ("1.2.3", (1, 2, 3))],
    ids=["major", "major-minor", "full"],
)
def test_parse_version_pads_short_versions(raw: str, expected: tuple[int, int, int]) -> None:
    assert rw._parse_version(raw) == expected


def test_require_bootstrapper_failure_and_success_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: (None, None))
    with pytest.raises(WrapperError, match=r"bootstrap\.runtime_missing"):
        rw._require_bootstrapper()

    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: ("/bin/fb", None))
    with pytest.raises(WrapperError, match="did not report a parseable version"):
        rw._require_bootstrapper()

    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: ("/bin/fb", "0.4.0"))
    with pytest.raises(WrapperError, match="older than required"):
        rw._require_bootstrapper()

    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: ("/bin/fb", "0.5.1"))
    assert rw._require_bootstrapper() == ("/bin/fb", "0.5.1")


def test_strict_object_and_constant_rejection() -> None:
    assert rw._strict_object([("a", 1), ("b", 2)]) == {"a": 1, "b": 2}
    with pytest.raises(ValueError, match="duplicate or forbidden"):
        rw._strict_object([("a", 1), ("a", 2)])
    with pytest.raises(ValueError, match="duplicate or forbidden"):
        rw._strict_object([("__proto__", 1)])
    with pytest.raises(ValueError, match="invalid JSON constant"):
        rw._reject_constant("NaN")


@pytest.mark.parametrize(
    "path",
    [
        "",
        "a" * (rw.MAX_PATH_LENGTH + 1),
        "a\\b",
        "/abs",
        "C:/drive",
        "bad\x01path",
        "\ufeffconfig.jsonc",
        "../escape",
        ".",
        "a//b",
        ".hidden/file",
        "unknown/file",
        "personas/builder.txt",
        "resources/rules",
        "resources/rules/a/b.md",
        "resources/other/x.md",
    ],
    ids=[
        "empty",
        "too-long",
        "backslash",
        "absolute",
        "drive-letter",
        "control-char",
        "bom",
        "parent-segment",
        "dot",
        "empty-segment",
        "hidden-segment",
        "unknown-top",
        "bad-persona-ext",
        "resources-root",
        "nested-single-file",
        "unknown-kind",
    ],
)
def test_validate_bundle_path_rejects_bad_paths(path: str) -> None:
    if path == "\ufeffconfig.jsonc":
        with pytest.raises(WrapperError, match="BOM"):
            rw._validate_bundle_path(path)
    else:
        with pytest.raises(WrapperError, match="invalid"):
            rw._validate_bundle_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "config.jsonc",
        "personas/builder.yaml",
        "resources/rules/a.md",
        "resources/permissions/p.jsonc",
        "resources/mcp/m.jsonc",
        "resources/commands/c.md",
        "resources/hooks/h.jsonc",
        "resources/guidance/g.md",
        "resources/skills/review/SKILL.md",
    ],
    ids=["config", "persona", "rule", "permission", "mcp", "command", "hook", "guidance", "skill"],
)
def test_validate_bundle_path_accepts_supported_layout(path: str) -> None:
    assert rw._validate_bundle_path(path) == path


def test_validate_bundle_content_rejects_bad_content() -> None:
    bad = [
        (b"bytes", "must be a string"),
        ("bad\x00", "NUL"),
        ("\ufeffcontent", "BOM"),
        ("\ud800", "UTF-8"),
        ("x" * (rw.MAX_FILE_BYTES + 1), "size cap"),
        ("secretref://KEY", "secret reference"),
        ("{{ secrets.KEY }}", "secret reference"),
        ('"secret_refs": {}', "secret reference"),
    ]
    for value, match in bad:
        with pytest.raises(WrapperError, match=match):
            rw._validate_bundle_content(value)
    assert rw._validate_bundle_content("safe\n") == "safe\n"


def test_verify_bundle_rejects_each_invalid_field_and_accepts_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    raw, digest = _raw()
    manifest = _manifest(expected_bundle_digest=digest)

    with pytest.raises(WrapperError, match="size cap"):
        rw._verify_and_parse_bundle(b"x" * (rw.MAX_BUNDLE_BYTES + 1), manifest)
    with pytest.raises(WrapperError, match=r"bootstrap\.digest_mismatch"):
        rw._verify_and_parse_bundle(raw, _manifest(expected_bundle_digest="0" * 64))
    with pytest.raises(WrapperError, match="valid UTF-8"):
        rw._verify_and_parse_bundle(b"\xff", _manifest(expected_bundle_digest=hashlib.sha256(b"\xff").hexdigest()))
    bom = b"\xef\xbb\xbf" + raw
    with pytest.raises(WrapperError, match="BOM"):
        rw._verify_and_parse_bundle(bom, _manifest(expected_bundle_digest=hashlib.sha256(bom).hexdigest()))
    duplicate = b'{"a":1,"a":2}'
    with pytest.raises(WrapperError, match="strict JSON"):
        rw._verify_and_parse_bundle(duplicate, _manifest(expected_bundle_digest=hashlib.sha256(duplicate).hexdigest()))
    for payload, match in (
        ([], "schema fields"),
        (_bundle(extra=1), "schema fields"),
        (_bundle(schemaVersion=2), "unsupported bundle schemaVersion"),
        (_bundle(agentId="bad id"), "agentId must be a safe identifier"),
        (_bundle(harness="unknown"), "supported target"),
        (_bundle(personaId="Bad Persona"), "kebab-case"),
        (_bundle(modelId=""), "1..256"),
        (_bundle(files=[]), "non-empty array"),
        (_bundle(files=[{"path": "config.jsonc", "content": "{}", "extra": 1}]), "exactly path and content"),
    ):
        bad_raw, bad_digest = _raw(payload)
        with pytest.raises(WrapperError, match=match):
            rw._verify_and_parse_bundle(bad_raw, _manifest(expected_bundle_digest=bad_digest))

    unsorted, unsorted_digest = _raw(_bundle(files=[{"path": "personas/builder.yaml", "content": "x"}, {"path": "config.jsonc", "content": "y"}]))
    with pytest.raises(WrapperError, match="sorted by path"):
        rw._verify_and_parse_bundle(unsorted, _manifest(expected_bundle_digest=unsorted_digest))
    case_collision, case_digest = _raw(_bundle(files=[{"path": "resources/rules/A.md", "content": "y"}, {"path": "resources/rules/a.md", "content": "x"}]))
    with pytest.raises(WrapperError, match="case-colliding"):
        rw._verify_and_parse_bundle(case_collision, _manifest(expected_bundle_digest=case_digest))

    for override, match in (
        ({"agent_version_id": "other"}, "agentVersionId"),
        ({"harness": "other"}, "harness"),
        ({"persona": "other"}, "personaId"),
        ({"model": "other"}, "modelId"),
    ):
        with pytest.raises(WrapperError, match=match):
            rw._verify_and_parse_bundle(raw, _manifest(expected_bundle_digest=digest, **override))
    too_many_files = _bundle(files=[{"path": f"resources/rules/{i:03d}.md", "content": "x"} for i in range(3)])
    too_many_raw, too_many_digest = _raw(too_many_files)
    monkeypatch.setattr(rw, "MAX_BUNDLE_FILES", 2)
    with pytest.raises(WrapperError, match="too many files"):
        rw._verify_and_parse_bundle(too_many_raw, _manifest(expected_bundle_digest=too_many_digest))

    assert rw._verify_and_parse_bundle(raw, manifest)["agentVersionId"] == "version-1"


def test_materialise_bundle_success_and_collision(tmp_path: Path) -> None:
    payload = _bundle()
    output_dir = tmp_path / "profile"
    rw._materialise_bundle(payload, output_dir)
    assert (output_dir / ".farna" / "config.jsonc").is_file()
    with pytest.raises(WrapperError, match="already exists"):
        rw._materialise_bundle(payload, output_dir)

    collision_dir = tmp_path / "collision"
    duplicate_payload = _bundle(files=[{"path": "config.jsonc", "content": "one"}, {"path": "config.jsonc", "content": "two"}])
    with pytest.raises(WrapperError, match="collision"):
        rw._materialise_bundle(duplicate_payload, collision_dir)


def test_materialise_local_source_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(WrapperError, match="local source requires"):
        rw._materialise_local_source(tmp_path)

    (tmp_path / ".farna").mkdir()
    (tmp_path / ".farna" / "config.jsonc").write_text("{}", encoding="utf-8")
    with pytest.raises(WrapperError, match="workspace root"):
        rw._materialise_local_source(tmp_path / "other")
    rw._materialise_local_source(tmp_path)

    (tmp_path / ".farna" / "link").symlink_to(tmp_path / ".farna" / "config.jsonc")
    with pytest.raises(WrapperError, match="symbolic links"):
        rw._materialise_local_source(tmp_path)


def test_bootstrapper_error_code_mapping() -> None:
    assert rw._bootstrapper_error_code("F016_SOURCE_DIGEST_MISMATCH bad", "") == "bootstrap.digest_mismatch"
    assert rw._bootstrapper_error_code("", "F010_RENDERER_MISMATCH") == "bootstrap.compile_failed"
    assert rw._bootstrapper_error_code("F999_UNKNOWN", "") == "bootstrap.compile_failed"
    assert rw._bootstrapper_error_code("no code", "") == "bootstrap.bootstrapper_failed"


def test_run_bootstrapper_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: ok)
    rw._run_bootstrapper(manifest, tmp_path, "/bin/fb")

    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(WrapperError, match=r"bootstrap\.runtime_missing"):
        rw._run_bootstrapper(manifest, tmp_path, "/bin/fb")

    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("x", 1)))
    with pytest.raises(WrapperError, match="timed out"):
        rw._run_bootstrapper(manifest, tmp_path, "/bin/fb")

    for result, match in (
        (SimpleNamespace(returncode=2, stdout="", stderr="F010_RENDERER_MISMATCH nope"), "bootstrap.compile_failed"),
        (SimpleNamespace(returncode=2, stdout="F016_SOURCE_DIGEST_MISMATCH", stderr=""), "bootstrap.digest_mismatch"),
        (SimpleNamespace(returncode=2, stdout="", stderr=""), "bootstrap.bootstrapper_failed"),
    ):
        monkeypatch.setattr(rw.subprocess, "run", lambda *a, r=result, **k: r)
        with pytest.raises(WrapperError, match=match):
            rw._run_bootstrapper(manifest, tmp_path, "/bin/fb")


def test_prepare_remote_source_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    monkeypatch.delenv("FARNA_CONTROL_AGENT_BUNDLE_PATH", raising=False)
    with pytest.raises(WrapperError, match="staged bundle path is missing"):
        rw._prepare_remote_source(manifest, tmp_path / "profile")

    monkeypatch.setenv("FARNA_CONTROL_AGENT_BUNDLE_PATH", str(tmp_path))
    with pytest.raises(WrapperError, match="could not be read"):
        rw._prepare_remote_source(manifest, tmp_path / "profile")

    raw, digest = _raw()
    bundle = tmp_path / "bundle.json"
    bundle.write_bytes(raw)
    monkeypatch.setenv("FARNA_CONTROL_AGENT_BUNDLE_PATH", str(bundle))
    rw._prepare_remote_source(_manifest(expected_bundle_digest=digest), tmp_path / "profile")
    assert (tmp_path / "profile" / ".farna" / "config.jsonc").is_file()


def test_write_provenance_with_and_without_lock_and_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest()
    output = tmp_path / "profile"
    (output / ".farna").mkdir(parents=True)
    rw._write_provenance(manifest=manifest, output_dir=output, bootstrapper_version="0.5.1", outcome="ok", harness_exit_code=0)
    first = json.loads((output / rw.PROVENANCE_FILE).read_text(encoding="utf-8"))
    assert first["generated_lock_sha256"] is None

    lock = output / ".farna" / "lock.json"
    lock.write_text("{}", encoding="utf-8")
    rw._write_provenance(manifest=manifest, output_dir=output, bootstrapper_version="0.5.1", outcome="ok", harness_exit_code=3)
    second = json.loads((output / rw.PROVENANCE_FILE).read_text(encoding="utf-8"))
    assert second["generated_lock_sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert second["harness_exit_code"] == 3

    original_write_text = Path.write_text

    def _boom(self: Path, *args: object, **kwargs: object) -> int:
        if self.name == rw.PROVENANCE_FILE:
            raise OSError("disk full")
        return original_write_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", _boom)
    rw._write_provenance(manifest=manifest, output_dir=output, bootstrapper_version="0.5.1", outcome="ok", harness_exit_code=0)


def test_harness_env_includes_opencode_paths_only_when_present(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    monkeypatch.setenv("FARNA_CONTROL_URL", "https://control")
    monkeypatch.setenv("KEEP", "yes")
    manifest = _manifest()
    bare = rw._harness_env(tmp_path, manifest)
    assert bare["KEEP"] == "yes"
    assert "FARNA_CONTROL_URL" not in bare
    assert "OPENCODE_CONFIG" not in bare
    assert bare["FARNA_BOOTSTRAP_PROFILE"] == str(tmp_path)

    (tmp_path / "opencode.jsonc").write_text("{}", encoding="utf-8")
    (tmp_path / ".opencode").mkdir()
    with_config = rw._harness_env(tmp_path, manifest)
    assert with_config["OPENCODE_CONFIG"] == str(tmp_path / "opencode.jsonc")
    assert with_config["OPENCODE_CONFIG_DIR"] == str(tmp_path / ".opencode")

    other = rw._harness_env(tmp_path, _manifest(harness="claudecode"))
    assert "OPENCODE_CONFIG" not in other


_TRACE_PLUGIN_PACKAGE = "@langfuse/opencode-observability-plugin"
_TRACE_PLUGIN_FILE_URL = "file:///opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js"


def test_preinstalled_trace_plugin_path_is_the_runner_image_file_url() -> None:
    assert rw.PREINSTALLED_TRACE_PLUGIN_PATH == "/opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js"
    assert rw._file_url_for_path(Path(rw.PREINSTALLED_TRACE_PLUGIN_PATH)) == _TRACE_PLUGIN_FILE_URL


def test_rewrite_trace_plugin_config_preserves_options_and_unrelated_plugins() -> None:
    content = json.dumps(
        {
            "provider": {"broker": True},
            "plugin": [
                "other-plugin",
                [_TRACE_PLUGIN_PACKAGE, {"tags": ["farna:run_id=r1", "farna:node_id=n1"]}],
                ["another-plugin", {"enabled": True}],
                _TRACE_PLUGIN_PACKAGE,
            ],
        }
    )

    rewritten = rw.rewrite_trace_plugin_config(content, _TRACE_PLUGIN_FILE_URL)

    parsed = json.loads(rewritten)
    assert parsed["provider"] == {"broker": True}
    assert parsed["plugin"] == [
        "other-plugin",
        [_TRACE_PLUGIN_FILE_URL, {"tags": ["farna:run_id=r1", "farna:node_id=n1"]}],
        ["another-plugin", {"enabled": True}],
        _TRACE_PLUGIN_FILE_URL,
    ]


def test_rewrite_trace_plugin_config_matches_versioned_specs_only() -> None:
    content = json.dumps(
        {
            "plugin": [
                f"{_TRACE_PLUGIN_PACKAGE}@0.7.0",
                [f"{_TRACE_PLUGIN_PACKAGE}@0.7.0", {"debug": True}],
                f"{_TRACE_PLUGIN_PACKAGE}-extra",
                "@other/plugin@1.0.0",
                [123, {"x": 1}],
            ]
        }
    )

    parsed = json.loads(rw.rewrite_trace_plugin_config(content, _TRACE_PLUGIN_FILE_URL))

    assert parsed["plugin"] == [
        _TRACE_PLUGIN_FILE_URL,
        [_TRACE_PLUGIN_FILE_URL, {"debug": True}],
        f"{_TRACE_PLUGIN_PACKAGE}-extra",
        "@other/plugin@1.0.0",
        [123, {"x": 1}],
    ]


def test_rewrite_trace_plugin_config_is_idempotent_and_rewrites_duplicates() -> None:
    content = json.dumps({"plugin": [_TRACE_PLUGIN_PACKAGE, [f"{_TRACE_PLUGIN_PACKAGE}@0.7.0", {"tags": ["t"]}]]})

    once = rw.rewrite_trace_plugin_config(content, _TRACE_PLUGIN_FILE_URL)
    twice = rw.rewrite_trace_plugin_config(once, _TRACE_PLUGIN_FILE_URL)

    assert twice == once
    assert json.loads(once)["plugin"] == [_TRACE_PLUGIN_FILE_URL, [_TRACE_PLUGIN_FILE_URL, {"tags": ["t"]}]]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"provider": {}}),
        json.dumps({"plugin": "not-a-list"}),
        json.dumps({"plugin": ["other-plugin", f"{_TRACE_PLUGIN_PACKAGE}-extra"]}),
    ],
    ids=["invalid-json", "not-object", "no-plugin-key", "plugin-not-list", "no-matching-entry"],
)
def test_rewrite_trace_plugin_config_leaves_invalid_or_unmatched_content_unchanged(content: str) -> None:
    assert rw.rewrite_trace_plugin_config(content, _TRACE_PLUGIN_FILE_URL) == content


def test_harness_env_rewrites_trace_plugin_when_preinstalled_file_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_file = tmp_path / "preinstalled" / "index.js"
    plugin_file.parent.mkdir()
    plugin_file.write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setattr(rw, "PREINSTALLED_TRACE_PLUGIN_PATH", str(plugin_file))
    content = json.dumps({"plugin": [[_TRACE_PLUGIN_PACKAGE, {"tags": ["farna:run_id=r1"]}]]})
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", content)

    env = rw._harness_env(tmp_path, _manifest())

    plugin_url = "file:///" + plugin_file.as_posix().lstrip("/")
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["plugin"] == [[plugin_url, {"tags": ["farna:run_id=r1"]}]]


def test_harness_env_keeps_trace_package_spec_when_preinstalled_file_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rw, "PREINSTALLED_TRACE_PLUGIN_PATH", str(tmp_path / "absent" / "index.js"))
    content = json.dumps({"plugin": [[_TRACE_PLUGIN_PACKAGE, {"tags": ["farna:run_id=r1"]}]]})
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", content)

    env = rw._harness_env(tmp_path, _manifest())

    assert env["OPENCODE_CONFIG_CONTENT"] == content


def test_harness_env_leaves_non_opencode_trace_config_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_file = tmp_path / "preinstalled" / "index.js"
    plugin_file.parent.mkdir()
    plugin_file.write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setattr(rw, "PREINSTALLED_TRACE_PLUGIN_PATH", str(plugin_file))
    content = json.dumps({"plugin": [_TRACE_PLUGIN_PACKAGE]})
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", content)

    env = rw._harness_env(tmp_path, _manifest(harness="claudecode"))

    assert env["OPENCODE_CONFIG_CONTENT"] == content


def test_run_branches_in_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(tmp_path / "bootstrap-error.json"))
    manifest_path = _write_manifest(tmp_path, source="local")
    missing = tmp_path / "missing.sh"
    with pytest.raises(WrapperError, match=r"bootstrap\.command_missing"):
        rw.run(manifest_path, missing)

    command = tmp_path / "command.sh"
    command.write_text("   \n", encoding="utf-8")
    with pytest.raises(WrapperError, match="command file is empty"):
        rw.run(manifest_path, command)

    (tmp_path / ".farna").mkdir()
    command.write_text("echo ok", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rw, "_require_bootstrapper", lambda: ("/bin/fb", "0.5.1"))
    monkeypatch.setattr(rw, "_run_bootstrapper", lambda *_args: None)
    monkeypatch.setattr(rw.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=7))
    assert rw.run(manifest_path, command) == 7

    remote_manifest = _write_manifest(tmp_path, source="farna-control")
    monkeypatch.setattr(rw, "_prepare_remote_source", lambda *_args: None)
    assert rw.run(remote_manifest, command) == 7


def test_preflight_report_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_URL", "https://control")
    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: (None, None))
    report, code = rw.preflight_report()
    assert report["bootstrapper_present"] is False
    assert report["control_url_configured"] is True
    assert code == rw.WRAPPER_EXIT_CODE

    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: ("/bin/fb", None))
    report, code = rw.preflight_report()
    assert report["bootstrapper_compatible"] is False
    assert code == rw.WRAPPER_EXIT_CODE

    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: ("/bin/fb", "0.4.0"))
    _report, code = rw.preflight_report()
    assert code == rw.WRAPPER_EXIT_CODE

    monkeypatch.setattr(rw, "_probe_bootstrapper", lambda: ("/bin/fb", "0.5.1"))
    report, code = rw.preflight_report()
    assert report["bootstrapper_compatible"] is True
    assert code == 0


def test_main_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(rw, "preflight_report", lambda: ({"wrapper_present": True, "bootstrapper_present": False, "bootstrapper_version": None, "supported_targets": ["opencodev1"], "bootstrapper_compatible": False}, rw.WRAPPER_EXIT_CODE))
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(tmp_path / "preflight-error.json"))
    assert rw.main(["--preflight"]) == rw.WRAPPER_EXIT_CODE
    assert "bootstrap.runtime_missing" in json.loads((tmp_path / "preflight-error.json").read_text(encoding="utf-8"))["error_code"]

    monkeypatch.setattr(rw, "preflight_report", lambda: ({"wrapper_present": True, "bootstrapper_present": True, "bootstrapper_version": "0.5.0", "supported_targets": ["opencodev1"], "bootstrapper_compatible": False}, rw.WRAPPER_EXIT_CODE))
    assert rw.main(["--preflight"]) == rw.WRAPPER_EXIT_CODE
    assert json.loads((tmp_path / "preflight-error.json").read_text(encoding="utf-8"))["error_code"] == "bootstrap.version_incompatible"

    monkeypatch.setattr(rw, "preflight_report", lambda: ({"wrapper_present": True, "bootstrapper_present": True, "bootstrapper_version": "0.5.1", "supported_targets": ["opencodev1"], "bootstrapper_compatible": True}, 0))
    capsys.readouterr()
    assert rw.main(["--preflight"]) == 0
    assert json.loads(capsys.readouterr().out)["wrapper_present"] is True

    with pytest.raises(SystemExit):
        rw.main([])

    manifest = _write_manifest(tmp_path, source="local")
    command = tmp_path / "command.sh"
    command.write_text("echo ok", encoding="utf-8")
    monkeypatch.setattr(rw, "run", lambda *_args: 0)
    assert rw.main(["--manifest", str(manifest), "--command-file", str(command)]) == 0

    def _raise_wrapper(_m: Path, _c: Path) -> int:
        raise WrapperError("bootstrap.digest_mismatch", "bad")

    monkeypatch.setattr(rw, "run", _raise_wrapper)
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(tmp_path / "run-error.json"))
    assert rw.main(["--manifest", str(manifest), "--command-file", str(command)]) == rw.WRAPPER_EXIT_CODE
    assert json.loads((tmp_path / "run-error.json").read_text(encoding="utf-8"))["error_code"] == "bootstrap.digest_mismatch"

    def _raise_json(_m: Path, _c: Path) -> int:
        raise json.JSONDecodeError("bad", "doc", 0)

    monkeypatch.setattr(rw, "run", _raise_json)
    assert rw.main(["--manifest", str(manifest), "--command-file", str(command)]) == rw.WRAPPER_EXIT_CODE
    assert json.loads((tmp_path / "run-error.json").read_text(encoding="utf-8"))["error_code"] == "bootstrap.wrapper_failed"


def test_module_entrypoint_exits_with_main_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import runpy
    import sys

    monkeypatch.setattr(sys, "argv", ["farna-runner-wrapper", "--preflight"])
    monkeypatch.setenv("FARNA_BOOTSTRAP_ERROR_PATH", str(tmp_path / "preflight-error.json"))
    monkeypatch.setattr(rw.shutil, "which", lambda _name: None)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(Path(rw.__file__).resolve()), run_name="__main__")
    assert exc.value.code == rw.WRAPPER_EXIT_CODE
