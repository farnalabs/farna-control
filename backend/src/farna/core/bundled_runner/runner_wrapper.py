#!/usr/bin/env python3
"""Runner-side bootstrap wrapper for Farna Agent bundles.

The wrapper is the only process that handles the per-attempt bundle grant. It
materialises the isolated-fetch staged bundle into a run-scoped ``.farna``
source, runs the pinned bootstrapper to generate the harness profile, strips
the fetch-only environment, and then starts the harness with only runtime
environment variables. Bootstrap failures write a typed envelope for the
engine and never manufacture ``output.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ERROR_FILE = "/home/user/.farna/bootstrap-error.json"
RUNNER_MANIFEST_PATH = "/home/user/.farna/runner-manifest.json"
RUNNER_COMMAND_PATH = "/home/user/.farna/harness-command.sh"
PROVENANCE_FILE = "bootstrap-provenance.json"
#: Preinstalled location of the opt-in Langfuse OpenCode trace plugin in the
#: first-party runner image (deploy/docker/runner-opencode.Dockerfile).
PREINSTALLED_TRACE_PLUGIN_PATH = "/opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin/dist/index.js"
_TRACE_PLUGIN_PACKAGE = "@langfuse/opencode-observability-plugin"

MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_BUNDLE_FILES = 512
MAX_FILE_BYTES = 512 * 1024
MAX_PATH_LENGTH = 512
MIN_BOOTSTRAPPER_VERSION = (0, 5, 1)
SUPPORTED_TARGETS = ("opencodev1",)
WRAPPER_EXIT_CODE = 78
#: Shell probe the runner executes in the workspace before invoking the wrapper
#: (shared by the bundled Docker dispatch and the provider-mediated sandbox path).
RUNNER_RUNTIME_PREFLIGHT_SCRIPT = (
    "test -x /usr/local/bin/farna-runner-wrapper"
    " && command -v farna-bootstrapper >/dev/null 2>&1"
    " && command -v node >/dev/null 2>&1"
    " && command -v python3 >/dev/null 2>&1"
    " && FARNA_BOOTSTRAP_ERROR_PATH=/tmp/farna-runner-preflight-error.json"
    " python3 /usr/local/bin/farna-runner-wrapper --preflight >/dev/null 2>&1"
)

FETCH_ONLY_ENV = frozenset(
    {
        "FARNA_CONTROL_AGENT_BUNDLE_TOKEN",
        "FARNA_CONTROL_URL",
        "FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID",
        "FARNA_CONTROL_AGENT_BUNDLE_DIGEST",
        "FARNA_CONTROL_AGENT_BUNDLE_PATH",
        "FARNA_BOOTSTRAP_ERROR_PATH",
    }
)
BOOTSTRAPPER_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LANG_ALL",
        "TMPDIR",
        "TEMP",
        "TMP",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
REQUIRED_MANIFEST_FIELDS = (
    "schema_version",
    "agent_version_id",
    "expected_bundle_digest",
    "harness",
    "persona",
    "model",
    "prompt_path",
    "source",
)
_BUNDLE_KEYS = frozenset({"schemaVersion", "agentId", "agentVersionId", "harness", "personaId", "modelId", "files"})
_BUNDLE_FILE_KEYS = frozenset({"path", "content"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PERSONA_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_BOOTSTRAPPER_CODE_RE = re.compile(r"\b(F\d{3}_[A-Z0-9_]+)\b")
_TOKEN_RE = re.compile(r"abg_[A-Za-z0-9_-]{20,}")
_SECRET_REFERENCE_RE = re.compile(r"(?i)(?:secretref://|\{\{\s*secrets\.|\"(?:secretref|secretrefs|secret_ref|secret_refs|vaultkey|vaultkeys|vault_key|vault_keys)\"\s*:)")
_SECRET_YAML_REFERENCE_RE = re.compile(r"(?im)^[ \t]*(?:secretref|secretrefs|secret_ref|secret_refs|vaultkey|vaultkeys|vault_key|vault_keys)[ \t]*:")
_RESOURCE_SINGLE_FILE_KINDS = frozenset({"rules", "permissions", "mcp", "commands", "hooks", "guidance"})
_FARNA_SOURCE_DIR = ".farna"
_ERR_BOOTSTRAP_COMPILE_FAILED = "bootstrap.compile_failed"
_ERR_AGENT_BUNDLE_INVALID = "agent_bundle.invalid"
_ERR_BOOTSTRAP_PATH_COLLISION = "bootstrap.path_collision"
_ERR_BOOTSTRAP_SOURCE_INVALID = "bootstrap.source_invalid"
_ERR_AGENT_BUNDLE_TOO_LARGE = "agent_bundle.too_large"
_ERR_BOOTSTRAP_MANIFEST_INVALID = "bootstrap.manifest_invalid"
_ERR_BOOTSTRAP_RUNTIME_MISSING = "bootstrap.runtime_missing"
_ERR_BOOTSTRAP_VERSION_INCOMPATIBLE = "bootstrap.version_incompatible"
_BOOTSTRAPPER_ERROR_CODES = {
    "F001_INVALID_CONFIG": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F002_SECRET_LITERAL": _ERR_AGENT_BUNDLE_INVALID,
    "F003_PATH_UNSAFE": _ERR_BOOTSTRAP_PATH_COLLISION,
    "F005_CONFLICT": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F007_DRIFT": _ERR_BOOTSTRAP_PATH_COLLISION,
    "F008_DECLARED_NOT_EMITTED": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F009_RENDER_FAILED": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F010_RENDERER_MISMATCH": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F011_PERMISSION_UNMAPPED": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F012_WRITE_FAILED": _ERR_BOOTSTRAP_COMPILE_FAILED,
    "F013_SOURCE_CONFIG": _ERR_BOOTSTRAP_SOURCE_INVALID,
    "F014_SOURCE_AUTH_FAILED": "agent_bundle.auth_failed",
    "F015_SOURCE_UNREACHABLE": "agent_bundle.unreachable",
    "F016_SOURCE_DIGEST_MISMATCH": "bootstrap.digest_mismatch",
    "F017_SOURCE_INVALID_BUNDLE": _ERR_AGENT_BUNDLE_INVALID,
    "F018_SOURCE_TOO_LARGE": _ERR_AGENT_BUNDLE_TOO_LARGE,
    "F019_SOURCE_PATH_UNSAFE": _ERR_AGENT_BUNDLE_INVALID,
    "F020_SOURCE_UNSUPPORTED_SCHEMA": _ERR_AGENT_BUNDLE_INVALID,
}


@dataclass(frozen=True)
class RunnerManifest:
    schema_version: int
    agent_version_id: str
    expected_bundle_digest: str
    harness: str
    persona: str
    model: str
    prompt_path: str
    source: str

    @classmethod
    def load(cls, path: Path) -> RunnerManifest:
        payload = json.loads(path.read_text(encoding="utf-8"))  # NOSONAR pythonsecurity:S8707 - engine-provided wrapper manifest path, not LLM/HTTP input
        if not isinstance(payload, dict):
            raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "manifest must be an object")
        missing = [key for key in REQUIRED_MANIFEST_FIELDS if key not in payload]
        if missing:
            raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, f"missing fields: {','.join(missing)}")
        if payload["schema_version"] != 1:
            raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "unsupported schema_version")
        digest = payload["expected_bundle_digest"]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "expected_bundle_digest must be lowercase SHA-256")
        source = _text(payload["source"], "source")
        if source not in {"local", "farna-control"}:
            raise WrapperError(_ERR_BOOTSTRAP_SOURCE_INVALID, f"unsupported source {source!r}")
        return cls(
            schema_version=1,
            agent_version_id=_text(payload["agent_version_id"], "agent_version_id"),
            expected_bundle_digest=digest,
            harness=_text(payload["harness"], "harness"),
            persona=_text(payload["persona"], "persona"),
            model=_text(payload["model"], "model"),
            prompt_path=_text(payload["prompt_path"], "prompt_path"),
            source=source,
        )


class WrapperError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def build_manifest_payload(
    *,
    agent_version_id: str,
    expected_bundle_digest: str,
    harness: str,
    persona: str,
    model: str,
    prompt_path: str,
    source: str,
) -> dict[str, Any]:
    """Build the canonical bootstrap-manifest object written by the runner."""
    return {
        "schema_version": 1,
        "agent_version_id": str(agent_version_id),
        "expected_bundle_digest": str(expected_bundle_digest),
        "harness": str(harness),
        "persona": str(persona),
        "model": str(model),
        "prompt_path": str(prompt_path),
        "source": str(source),
    }


def runner_wrapper_command(manifest_path: str = RUNNER_MANIFEST_PATH, command_path: str = RUNNER_COMMAND_PATH) -> str:
    """The shell command that invokes the installed wrapper contract."""
    return f"/usr/local/bin/farna-runner-wrapper --manifest {manifest_path} --command-file {command_path}"


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, f"{field} must be a non-empty string")
    return value


def _redact(text: str) -> str:
    redacted = _TOKEN_RE.sub("[redacted]", text)
    token = os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_TOKEN")
    if token:
        redacted = redacted.replace(token, "[redacted]")
    return redacted


def _error_path() -> Path:
    return Path(os.environ.get("FARNA_BOOTSTRAP_ERROR_PATH") or ERROR_FILE)


def _clear_error() -> None:
    """Remove any error envelope left behind by a previous attempt in this workspace."""
    path = _error_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise WrapperError("bootstrap.wrapper_failed", f"could not clear stale error envelope ({type(exc).__name__})") from exc


def _write_error(error: WrapperError) -> None:
    path = _error_path()
    payload = {"schema_version": 1, "stage": "bootstrap", "error_code": error.code, "detail": _redact(error.detail)[:1000]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"farna-runner-wrapper: could not write error file ({type(exc).__name__})\n")
    sys.stderr.write(f"farna-runner-wrapper: {error.code}\n")


def _bootstrapper_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key in BOOTSTRAPPER_ENV_ALLOWLIST}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env.setdefault("HOME", "/home/user")
    return env


def _runtime_env(*, fetch: bool) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in FETCH_ONLY_ENV}
    if fetch:
        for key in FETCH_ONLY_ENV:
            value = os.environ.get(key)
            if value:
                env[key] = value
    return env


def _probe_bootstrapper() -> tuple[str | None, str | None]:
    """Return ``(path, version)`` or ``(None, None)`` when absent."""
    path = shutil.which("farna-bootstrapper")
    if not path:
        return None, None
    try:
        result = subprocess.run(  # noqa: S603 - fixed binary resolved from PATH
            [path, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env=_bootstrapper_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if result.returncode != 0:
        return None, None
    return path, _extract_bootstrapper_version((result.stdout or "") + (result.stderr or ""))


def _digit_run_end(text: str, start: int) -> int:
    end = start
    while end < len(text) and text[end].isdecimal():
        end += 1
    return end


def _parse_version_at(text: str, start: int) -> str | None:
    position = start
    for _ in range(2):
        position = _digit_run_end(text, position)
        if position + 1 >= len(text) or text[position] != "." or not text[position + 1].isdecimal():
            return None
        position += 1
    return text[start : _digit_run_end(text, position)]


def _extract_bootstrapper_version(text: str) -> str | None:
    """Return the first ``major.minor.patch`` version in *text*, else ``None``."""
    for start in range(len(text)):
        precedes_digit = start > 0 and text[start - 1].isdecimal()
        if text[start].isdecimal() and not precedes_digit:
            version = _parse_version_at(text, start)
            if version is not None:
                return version
    return None


def _parse_version(version: str) -> tuple[int, int, int]:
    parts = [int(part) for part in version.split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def _require_bootstrapper() -> tuple[str, str]:
    path, version = _probe_bootstrapper()
    if path is None:
        raise WrapperError(_ERR_BOOTSTRAP_RUNTIME_MISSING, "farna-bootstrapper is not installed in the runner image")
    if version is None:
        raise WrapperError(_ERR_BOOTSTRAP_VERSION_INCOMPATIBLE, "farna-bootstrapper did not report a parseable version")
    if _parse_version(version) < MIN_BOOTSTRAPPER_VERSION:
        minimum = ".".join(str(part) for part in MIN_BOOTSTRAPPER_VERSION)
        raise WrapperError(_ERR_BOOTSTRAP_VERSION_INCOMPATIBLE, f"farna-bootstrapper {version} is older than required {minimum}")
    return path, version


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)) or "__proto__" in keys:
        raise ValueError("duplicate or forbidden JSON key")
    return dict(pairs)


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant {value}")


def _utf16_key(value: str) -> bytes:
    return value.encode("utf-16-be")


def _validate_bundle_path(path: Any) -> str:  # NOSONAR S3776 - one bundle path safety contract over constructed path arms
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LENGTH:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file path must be a bounded non-empty relative path")
    if "\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file path must be a relative POSIX path")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file path contains a control character")
    if path.startswith("\ufeff"):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file path contains a BOM")
    segments = path.split("/")
    if any(segment in {"", ".", ".."} or segment.startswith(".") for segment in segments):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file path contains an unsafe segment")
    if path == "config.jsonc":
        return path
    if len(segments) == 2 and segments[0] == "personas" and path.endswith(".yaml"):
        return path
    if segments[0] == "resources" and len(segments) >= 3:
        kind = segments[1]
        leaf_count = len(segments) - 2
        if kind == "skills":
            return path
        if kind in _RESOURCE_SINGLE_FILE_KINDS and leaf_count == 1:
            return path
    raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file path is outside the supported .farna source layout")


def _validate_bundle_content(content: Any) -> str:
    if not isinstance(content, str):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file content must be a string")
    if "\x00" in content:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file content contains a NUL character")
    if content.startswith("\ufeff"):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file content starts with a BOM")
    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file content must be valid UTF-8") from exc
    if len(encoded) > MAX_FILE_BYTES:
        raise WrapperError(_ERR_AGENT_BUNDLE_TOO_LARGE, "bundle file content exceeds the size cap")
    if _SECRET_REFERENCE_RE.search(content) or _SECRET_YAML_REFERENCE_RE.search(content):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file content contains a secret reference")
    return content


def _verify_and_parse_bundle(raw: bytes, manifest: RunnerManifest) -> dict[str, Any]:  # NOSONAR S3776 - one bundle verification contract over schema, digest and identity arms
    if len(raw) > MAX_BUNDLE_BYTES:
        raise WrapperError(_ERR_AGENT_BUNDLE_TOO_LARGE, "bundle response exceeds the size cap")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != manifest.expected_bundle_digest:
        raise WrapperError("bootstrap.digest_mismatch", "raw bundle bytes did not match the pinned digest")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle response is not valid UTF-8") from exc
    if text.startswith("\ufeff"):
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle response must not start with a BOM")
    try:
        payload = json.loads(text, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    except ValueError as exc:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle response is not strict JSON") from exc
    if not isinstance(payload, dict) or set(payload.keys()) != _BUNDLE_KEYS:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle must contain exactly the schema fields")
    if payload.get("schemaVersion") != 1:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "unsupported bundle schemaVersion")
    for field in ("agentId", "agentVersionId"):
        if not isinstance(payload.get(field), str) or not _SAFE_ID_RE.fullmatch(payload[field]):
            raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, f"bundle {field} must be a safe identifier")
    harness = payload.get("harness")
    if harness not in SUPPORTED_TARGETS:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle harness must be a supported target")
    persona = payload.get("personaId")
    if not isinstance(persona, str) or not _PERSONA_ID_RE.fullmatch(persona) or len(persona) > 64:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle personaId must be a lower-case kebab-case identifier")
    model_id = payload.get("modelId")
    if not isinstance(model_id, str) or not model_id or len(model_id) > 256:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle modelId must be 1..256 characters")
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle files must be a non-empty array")
    if len(files) > MAX_BUNDLE_FILES:
        raise WrapperError(_ERR_AGENT_BUNDLE_TOO_LARGE, "bundle carries too many files")
    previous = ""
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict) or set(entry.keys()) != _BUNDLE_FILE_KEYS:
            raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle file entries must contain exactly path and content")
        path = _validate_bundle_path(entry["path"])
        _validate_bundle_content(entry["content"])
        if previous and _utf16_key(previous) >= _utf16_key(path):
            raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle files must be sorted by path with no duplicates")
        if path.lower() in seen:
            raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "bundle contains a case-colliding path")
        previous = path
        seen.add(path.lower())
    if str(payload["agentVersionId"]) != manifest.agent_version_id:
        raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "bundle agentVersionId does not match the manifest")
    if str(harness) != manifest.harness:
        raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "bundle harness does not match the manifest")
    if str(persona) != manifest.persona:
        raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "bundle personaId does not match the manifest")
    if str(model_id) != manifest.model:
        raise WrapperError(_ERR_BOOTSTRAP_MANIFEST_INVALID, "bundle modelId does not match the manifest")
    return payload


def _materialise_bundle(payload: dict[str, Any], output_dir: Path) -> None:
    source_root = output_dir / _FARNA_SOURCE_DIR
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if source_root.exists():
        raise WrapperError(_ERR_BOOTSTRAP_PATH_COLLISION, ".farna source directory already exists in the run-scoped profile")
    source_root.mkdir(mode=0o700)
    for entry in payload["files"]:
        target = source_root.joinpath(*str(entry["path"]).split("/"))
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.exists() or target.is_symlink():
            raise WrapperError(_ERR_BOOTSTRAP_PATH_COLLISION, f"bundle path collision: {entry['path']}")
        with target.open("x", encoding="utf-8", newline="") as handle:
            handle.write(str(entry["content"]))
        target.chmod(0o644)


def _materialise_local_source(output_dir: Path) -> None:
    source = Path.cwd() / _FARNA_SOURCE_DIR
    if source.is_symlink() or not source.is_dir():
        raise WrapperError(_ERR_BOOTSTRAP_SOURCE_INVALID, "local source requires a real .farna directory in the workspace")
    if output_dir != Path.cwd():
        raise WrapperError(_ERR_BOOTSTRAP_PATH_COLLISION, "local source generates into the workspace root")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise WrapperError(_ERR_BOOTSTRAP_SOURCE_INVALID, "local source must not contain symbolic links")


def _bootstrapper_error_code(stderr: str, stdout: str) -> str:
    match = _BOOTSTRAPPER_CODE_RE.search(stderr or "") or _BOOTSTRAPPER_CODE_RE.search(stdout or "")
    if match:
        return _BOOTSTRAPPER_ERROR_CODES.get(match.group(1), _ERR_BOOTSTRAP_COMPILE_FAILED)
    return "bootstrap.bootstrapper_failed"


def _run_bootstrapper(manifest: RunnerManifest, output_dir: Path, bootstrapper_path: str) -> None:
    command = [
        bootstrapper_path,
        "generate",
        "--source",
        "local",
        "--persona",
        manifest.persona,
    ]
    try:
        result = subprocess.run(  # noqa: S603 - resolved bootstrapper binary with fixed argv
            command,
            cwd=output_dir,
            env=_bootstrapper_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
    except FileNotFoundError as exc:
        raise WrapperError(_ERR_BOOTSTRAP_RUNTIME_MISSING, "farna-bootstrapper could not be started") from exc
    except subprocess.TimeoutExpired as exc:
        raise WrapperError("bootstrap.bootstrapper_failed", "bootstrapper generate timed out") from exc
    if result.returncode != 0:
        detail = _redact((result.stderr or result.stdout or "bootstrapper exited without diagnostics").strip())[-500:]
        raise WrapperError(_bootstrapper_error_code(result.stderr or "", result.stdout or ""), detail)


def _prepare_remote_source(manifest: RunnerManifest, output_dir: Path) -> None:
    bundle_path = os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_PATH")
    if not bundle_path:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "staged bundle path is missing for remote source")
    try:
        raw = Path(bundle_path).read_bytes()
    except OSError as exc:
        raise WrapperError(_ERR_AGENT_BUNDLE_INVALID, "staged bundle file could not be read") from exc
    payload = _verify_and_parse_bundle(raw, manifest)
    _materialise_bundle(payload, output_dir)


def _write_provenance(
    *,
    manifest: RunnerManifest,
    output_dir: Path,
    bootstrapper_version: str,
    outcome: str,
    harness_exit_code: int | None,
) -> None:
    lock_path = output_dir / _FARNA_SOURCE_DIR / "lock.json"
    lock_digest: str | None = None
    if lock_path.is_file():
        lock_digest = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    payload = {
        "schema_version": 1,
        "agent_version_id": manifest.agent_version_id,
        "bundle_digest": manifest.expected_bundle_digest,
        "source": manifest.source,
        "bootstrapper_version": bootstrapper_version,
        "harness": manifest.harness,
        "persona": manifest.persona,
        "model": manifest.model,
        "profile_dir": str(output_dir),
        "generated_lock_sha256": lock_digest,
        "outcome": outcome,
        "harness_exit_code": harness_exit_code,
    }
    try:
        (output_dir / PROVENANCE_FILE).write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    except OSError:
        return


def _trace_plugin_spec_matches(spec: str) -> bool:
    """True for the bare package spec or a versioned ``@scope/name@version`` form."""
    return spec == _TRACE_PLUGIN_PACKAGE or spec.startswith(f"{_TRACE_PLUGIN_PACKAGE}@")


def _rewrite_trace_plugin_entry(entry: Any, plugin_file_url: str) -> Any:
    if isinstance(entry, str):
        return plugin_file_url if _trace_plugin_spec_matches(entry) else entry
    if isinstance(entry, list) and entry and isinstance(entry[0], str) and _trace_plugin_spec_matches(entry[0]):
        return [plugin_file_url, *entry[1:]]
    return entry


def rewrite_trace_plugin_config(content: str, plugin_file_url: str) -> str:
    """Point Langfuse trace plugin entries at the preinstalled file URL.

    Matches the bare package spec and versioned spellings
    (``@langfuse/opencode-observability-plugin@<version>``), preserving each
    entry's options (such as ``tags``) and every unrelated plugin entry.
    Returns *content* unchanged when it is not a JSON object with a list
    ``plugin`` field, or when no entry names the trace plugin. Applying the
    rewrite twice is a no-op.
    """
    try:
        parsed = json.loads(content)
    except (TypeError, ValueError):
        return content
    if not isinstance(parsed, dict):
        return content
    plugins = parsed.get("plugin")
    if not isinstance(plugins, list):
        return content
    rewritten = [_rewrite_trace_plugin_entry(entry, plugin_file_url) for entry in plugins]
    if rewritten == plugins:
        return content
    parsed["plugin"] = rewritten
    return json.dumps(parsed, separators=(",", ":"), sort_keys=True)


def _file_url_for_path(path: Path) -> str:
    """Return a ``file://`` URL for *path* without percent-encoding ``@``."""
    return "file:///" + path.as_posix().lstrip("/")


def _preinstalled_trace_plugin_file_url() -> str | None:
    """Return the preinstalled trace plugin's file URL, or ``None`` when absent."""
    path = Path(PREINSTALLED_TRACE_PLUGIN_PATH)
    if not path.is_file():
        return None
    return _file_url_for_path(path)


def _harness_env(output_dir: Path, manifest: RunnerManifest) -> dict[str, str]:
    env = _runtime_env(fetch=False)
    env["FARNA_BOOTSTRAP_PROFILE"] = str(output_dir)
    env["FARNA_AGENT_PERSONA"] = manifest.persona
    env["FARNA_AGENT_MODEL"] = manifest.model
    env["FARNA_AGENT_PROMPT_PATH"] = manifest.prompt_path
    if manifest.harness in {"opencode", "opencodev1"}:
        config_path = output_dir / "opencode.jsonc"
        config_dir = output_dir / ".opencode"
        if config_path.is_file():
            env["OPENCODE_CONFIG"] = str(config_path)
        if config_dir.is_dir():
            env["OPENCODE_CONFIG_DIR"] = str(config_dir)
        config_content = env.get("OPENCODE_CONFIG_CONTENT")
        if isinstance(config_content, str):
            plugin_file_url = _preinstalled_trace_plugin_file_url()
            if plugin_file_url is not None:
                env["OPENCODE_CONFIG_CONTENT"] = rewrite_trace_plugin_config(config_content, plugin_file_url)
    return env


def run(manifest_path: Path, command_path: Path) -> int:
    _clear_error()
    manifest = RunnerManifest.load(manifest_path)
    if not command_path.is_file():
        raise WrapperError("bootstrap.command_missing", "harness command file is missing")
    command = command_path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707 - engine-provided wrapper command path, not LLM/HTTP input
    if not command.strip():
        raise WrapperError("bootstrap.command_missing", "harness command file is empty")
    bootstrapper_path, bootstrapper_version = _require_bootstrapper()
    if manifest.source == "farna-control":
        output_dir = manifest_path.parent / "profile"
        _prepare_remote_source(manifest, output_dir)
    else:
        output_dir = Path.cwd()
        _materialise_local_source(output_dir)
    _run_bootstrapper(manifest, output_dir, bootstrapper_path)
    harness_env = _harness_env(output_dir, manifest)
    result = subprocess.run(["bash", "-lc", command], env=harness_env, check=False)  # noqa: S603, S607  # NOSONAR pythonsecurity:S6350 - executes the engine-written harness command file
    _write_provenance(
        manifest=manifest,
        output_dir=output_dir,
        bootstrapper_version=bootstrapper_version,
        outcome="ok",
        harness_exit_code=result.returncode,
    )
    return result.returncode


def preflight_report() -> tuple[dict[str, Any], int]:
    path, version = _probe_bootstrapper()
    compatible = False
    if path is not None and version is not None:
        compatible = _parse_version(version) >= MIN_BOOTSTRAPPER_VERSION
    report = {
        "schema_version": 1,
        "wrapper_present": True,
        "bootstrapper_present": path is not None,
        "bootstrapper_path": path,
        "bootstrapper_version": version,
        "min_bootstrapper_version": ".".join(str(part) for part in MIN_BOOTSTRAPPER_VERSION),
        "bootstrapper_compatible": compatible,
        "supported_targets": list(SUPPORTED_TARGETS),
        "control_url_configured": bool(os.environ.get("FARNA_CONTROL_URL")),
    }
    if path is None:
        return report, WRAPPER_EXIT_CODE
    if not compatible:
        return report, WRAPPER_EXIT_CODE
    return report, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Farna runner bootstrap wrapper")
    parser.add_argument("--manifest")
    parser.add_argument("--command-file")
    parser.add_argument("--preflight", action="store_true", help="Report runner runtime preflight diagnostics as JSON")
    args = parser.parse_args(argv)
    if args.preflight:
        report, code = preflight_report()
        if code != 0:
            _write_error(
                WrapperError(
                    _ERR_BOOTSTRAP_RUNTIME_MISSING if report["bootstrapper_present"] is False else _ERR_BOOTSTRAP_VERSION_INCOMPATIBLE,
                    "runner runtime preflight failed",
                )
            )
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        return code
    if not args.manifest or not args.command_file:
        parser.error("--manifest and --command-file are required unless --preflight is used")
    try:
        return run(Path(args.manifest), Path(args.command_file))
    except WrapperError as exc:
        _write_error(exc)
        return WRAPPER_EXIT_CODE
    except (OSError, json.JSONDecodeError) as exc:
        error = WrapperError("bootstrap.wrapper_failed", type(exc).__name__)
        _write_error(error)
        return WRAPPER_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())
