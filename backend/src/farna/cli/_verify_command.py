"""Shared body for the ``evidence verify`` / ``release-evidence verify`` commands.

Both commands read a JSON artefact, read the pre-published Ed25519 public key,
run an offline verifier and exit 0 (valid) or 1 (invalid). That shape is kept in
ONE place so the two commands cannot drift apart (FAR-2936); each command only
supplies its verifier and its human-readable formatter.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import click

__all__ = ["VerificationResult", "run_verify_command"]


class VerificationResult(Protocol):
    """The interface both offline verification results share."""

    @property
    def valid(self) -> bool: ...

    def to_dict(self) -> dict[str, Any]: ...


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"could not read the {label} {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise click.ClickException(f"the {label} root must be a JSON object")
    return document


def _read_public_key(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise click.ClickException(f"could not read the public key {path}: {exc}") from exc


def run_verify_command(
    *,
    context: click.Context,
    artefact: Path,
    public_key_path: Path,
    as_json: bool,
    artefact_label: str,
    verifier: Callable[[dict[str, Any], str], VerificationResult],
    formatter: Callable[[Any], str],
) -> None:
    """Read, verify and report one offline artefact; exit 0 when valid, 1 otherwise."""
    document = _read_json_object(artefact, artefact_label)
    public_key_pem = _read_public_key(public_key_path)
    result = verifier(document, public_key_pem)
    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo(formatter(result))
    context.exit(0 if result.valid else 1)
