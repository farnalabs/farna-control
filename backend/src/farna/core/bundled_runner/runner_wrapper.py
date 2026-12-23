"""Runner-side bootstrap wrapper for Farna Agent bundles.

The wrapper is the only process that handles the per-attempt bundle grant. It
runs the bootstrapper with the fetch-only environment, removes those variables,
and then starts the harness with an explicit allowlist. Bootstrap failures write
a typed envelope for the engine and never manufacture ``output.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ERROR_FILE = "/home/user/.farna/bootstrap-error.json"
FETCH_ONLY_ENV = frozenset(
    {
        "FARNA_CONTROL_AGENT_BUNDLE_TOKEN",
        "FARNA_CONTROL_URL",
        "FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID",
        "FARNA_CONTROL_AGENT_BUNDLE_DIGEST",
        "FARNA_CONTROL_AGENT_BUNDLE_PATH",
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
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise WrapperError("bootstrap.manifest_invalid", "manifest must be an object")
        missing = [key for key in REQUIRED_MANIFEST_FIELDS if key not in payload]
        if missing:
            raise WrapperError("bootstrap.manifest_invalid", f"missing fields: {','.join(missing)}")
        if payload["schema_version"] != 1:
            raise WrapperError("bootstrap.manifest_invalid", "unsupported schema_version")
        digest = payload["expected_bundle_digest"]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise WrapperError("bootstrap.manifest_invalid", "expected_bundle_digest must be lowercase SHA-256")
        return cls(
            schema_version=1,
            agent_version_id=_text(payload["agent_version_id"], "agent_version_id"),
            expected_bundle_digest=digest,
            harness=_text(payload["harness"], "harness"),
            persona=_text(payload["persona"], "persona"),
            model=_text(payload["model"], "model"),
            prompt_path=_text(payload["prompt_path"], "prompt_path"),
            source=_text(payload["source"], "source"),
        )


class WrapperError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WrapperError("bootstrap.manifest_invalid", f"{field} must be a non-empty string")
    return value


def _write_error(error: WrapperError) -> None:
    path = Path(os.environ.get("FARNA_BOOTSTRAP_ERROR_PATH", ERROR_FILE))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, "stage": "bootstrap", "error_code": error.code, "detail": error.detail}, sort_keys=True) + "\n", encoding="utf-8")


def _runtime_env(*, fetch: bool) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in FETCH_ONLY_ENV}
    if fetch:
        for key in FETCH_ONLY_ENV:
            value = os.environ.get(key)
            if value:
                env[key] = value
    return env


def _run_bootstrapper(manifest: RunnerManifest, profile_dir: Path) -> None:
    if manifest.source == "local":
        source_args: list[str] = ["--source", "local"]
    elif manifest.source == "farna-control":
        if not os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_TOKEN"):
            raise WrapperError("bootstrap.token_missing", "bundle token is required for remote source")
        if not os.environ.get("FARNA_CONTROL_URL"):
            raise WrapperError("bootstrap.control_url_missing", "control URL is required for remote source")
        source_args = [
            "--source",
            "farna-control",
            "--agent-version-id",
            manifest.agent_version_id,
            "--expect-digest",
            manifest.expected_bundle_digest,
        ]
    else:
        raise WrapperError("bootstrap.source_invalid", f"unsupported source {manifest.source!r}")
    command = ["farna-bootstrapper", "generate", *source_args, "--persona", manifest.persona, "--strict"]
    profile_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(  # noqa: S603
        command,
        cwd=profile_dir,
        env=_runtime_env(fetch=True),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "bootstrapper exited without diagnostics").strip()[-500:]
        raise WrapperError("bootstrap.bootstrapper_failed", detail)


def run(manifest_path: Path, command_path: Path) -> int:
    manifest = RunnerManifest.load(manifest_path)
    if not command_path.is_file():
        raise WrapperError("bootstrap.command_missing", "harness command file is missing")
    command = command_path.read_text(encoding="utf-8")
    if not command.strip():
        raise WrapperError("bootstrap.command_missing", "harness command file is empty")
    profile_dir = manifest_path.parent / "profile"
    _run_bootstrapper(manifest, profile_dir)
    harness_env = _runtime_env(fetch=False)
    harness_env["FARNA_BOOTSTRAP_PROFILE"] = str(profile_dir)
    harness_env["FARNA_AGENT_PERSONA"] = manifest.persona
    harness_env["FARNA_AGENT_MODEL"] = manifest.model
    harness_env["FARNA_AGENT_PROMPT_PATH"] = manifest.prompt_path
    return subprocess.run(["bash", "-lc", command], env=harness_env, check=False).returncode  # noqa: S603, S607


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Farna runner bootstrap wrapper")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--command-file", required=True)
    args = parser.parse_args(argv)
    try:
        return run(Path(args.manifest), Path(args.command_file))
    except WrapperError as exc:
        _write_error(exc)
        return 78
    except (OSError, json.JSONDecodeError) as exc:
        error = WrapperError("bootstrap.wrapper_failed", type(exc).__name__)
        _write_error(error)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
