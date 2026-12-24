#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from verify_helm_runner_replicas import HarnessError
from verify_helm_runner_replicas_separate_hosts import (
    HostEndpoint,
    SeparateHostsPlan,
    build_host_endpoint,
    build_separate_hosts_plan,
)

_KEY_TYPE_RE = re.compile(r"^(?:ssh-|ecdsa-|sk-)[A-Za-z0-9@._-]+$")


def _required_env(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise HarnessError(f"{name} is required and must not be empty")
    return value


def _parse_port(raw: str, label: str) -> int:
    value = raw.strip()
    if not value.isdigit():
        raise HarnessError(f"host {label} SSH port must be an integer: {raw!r}")
    port = int(value)
    if not 1 <= port <= 65535:
        raise HarnessError(f"host {label} SSH port out of range: {port}")
    return port


def validate_inputs(environ: Mapping[str, str] | None = None) -> SeparateHostsPlan:
    env = os.environ if environ is None else environ
    host_a = _required_env(env, "HOST_A")
    host_b = _required_env(env, "HOST_B")
    repo_a = _required_env(env, "HOST_A_REPO")
    repo_b = _required_env(env, "HOST_B_REPO")
    cluster = _required_env(env, "CLUSTER_NAME")
    port_a = _parse_port(env.get("HOST_A_SSH_PORT", "22"), "a")
    port_b = _parse_port(env.get("HOST_B_SSH_PORT", "22"), "b")
    endpoint_a = build_host_endpoint("a", host_a, ssh_port=port_a, address=env.get("HOST_A_ADDRESS", ""), repo_root=repo_a)
    endpoint_b = build_host_endpoint("b", host_b, ssh_port=port_b, address=env.get("HOST_B_ADDRESS", ""), repo_root=repo_b)
    return build_separate_hosts_plan(endpoint_a, endpoint_b, cluster)


def _validate_private_key(content: str) -> None:
    if "-----BEGIN " not in content or "PRIVATE KEY-----" not in content:
        raise HarnessError("SSH_PRIVATE_KEY must contain a PEM private key")


def _expected_known_host_tokens(endpoint: HostEndpoint) -> set[str]:
    host = endpoint.host.lower()
    if endpoint.ssh_port == 22:
        return {host, f"[{host}]:22"}
    return {f"[{host}]:{endpoint.ssh_port}"}


def _validate_known_hosts_entry(line: str) -> tuple[set[str], bool]:
    parts = line.split()
    if parts[0].startswith("@"):
        raise HarnessError(f"known_hosts marker lines are not allowed: {line!r}")
    if len(parts) < 3:
        raise HarnessError(f"malformed known_hosts entry: {line!r}")
    hosts_field, key_type, key_data = parts[0], parts[1], parts[2]
    if not _KEY_TYPE_RE.fullmatch(key_type):
        raise HarnessError(f"unsupported known_hosts key type: {key_type!r}")
    try:
        decoded = base64.b64decode(key_data.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise HarnessError(f"known_hosts entry has a non-base64 key for {hosts_field!r}") from exc
    if not decoded:
        raise HarnessError(f"known_hosts entry has an empty key for {hosts_field!r}")
    hashed = hosts_field.startswith("|")
    tokens = set() if hashed else {token.strip().lower() for token in hosts_field.split(",") if token.strip()}
    return tokens, hashed


def _validate_known_hosts(content: str, endpoint_a: HostEndpoint, endpoint_b: HostEndpoint) -> None:
    seen_hosts: set[str] = set()
    entries = 0
    hashed_entries = 0
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        tokens, hashed = _validate_known_hosts_entry(line)
        entries += 1
        if hashed:
            hashed_entries += 1
        seen_hosts.update(tokens)
    if entries == 0:
        raise HarnessError("KNOWN_HOSTS must contain pinned host-key entries for both hosts")
    for label, endpoint in (("a", endpoint_a), ("b", endpoint_b)):
        expected = _expected_known_host_tokens(endpoint)
        if not expected & seen_hosts:
            wanted = " or ".join(sorted(expected))
            hint = " (hashed entries cannot be matched to both hosts)" if hashed_entries else ""
            raise HarnessError(f"KNOWN_HOSTS has no plain pinned host-key entry for host {label} ({wanted}){hint}")


def _write_private(path: Path, content: str) -> None:
    payload = content if content.endswith("\n") else f"{content}\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload.encode("utf-8"))
    path.chmod(0o600)


def install_ssh(environ: Mapping[str, str] | None = None, home: Path | None = None) -> tuple[Path, Path]:
    env = os.environ if environ is None else environ
    plan = validate_inputs(env)
    private_key = _required_env(env, "SSH_PRIVATE_KEY")
    known_hosts = _required_env(env, "KNOWN_HOSTS")
    _validate_private_key(private_key)
    _validate_known_hosts(known_hosts, plan.host_a, plan.host_b)
    ssh_dir = (Path(home) if home is not None else Path.home()) / ".ssh"
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ssh_dir.chmod(0o700)
    key_path = ssh_dir / "id_ed25519"
    known_path = ssh_dir / "known_hosts"
    _write_private(key_path, private_key)
    _write_private(known_path, known_hosts)
    return key_path, known_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate separate-hosts workflow inputs and install the pinned SSH key and known_hosts.")
    parser.add_argument("command", choices=("validate-inputs", "install-ssh"))
    args = parser.parse_args(argv)
    try:
        if args.command == "validate-inputs":
            validate_inputs()
        else:
            install_ssh()
    except (HarnessError, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
