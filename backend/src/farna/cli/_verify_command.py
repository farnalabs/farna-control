"""Shared body for the ``evidence verify`` / ``release-evidence verify`` commands.

Both commands read a JSON artefact, read the pre-published Ed25519 public key,
run an offline verifier and report the outcome. That shape is kept in ONE place
so the two commands cannot drift apart (FAR-2936); each command only supplies
its verifier and its human-readable formatter.

Exit codes follow the offline-verification outcome vocabulary (FAR-3146) so a
caller can tell a tampered artefact from one the verifier could not check:

* ``0`` — verified
* ``1`` — tampered (a value contradicts the signed artefact)
* ``2`` — unchecked (verification could not be completed on this input)
* ``3`` — unsigned (the artefact carries no signature)
* ``4`` — outcome not verified (intact, but its signed outcome is not verified)

The mapping lives here, not in either command, so both surfaces agree. The
release-evidence verifier exposes only ``valid`` (it has no finer outcome), so
it keeps the historic ``0``/``1`` contract — those are still within the
vocabulary (verified / did-not-verify), never a code it cannot justify.

Click itself exits ``2`` for a usage error. A usage error is raised while Click
parses the arguments, BEFORE ``run_verify_command`` runs, so it never reaches
the outcome path: a ``2`` produced here always means ``unchecked``. The
commands' help text states this, so a caller can read stderr to tell a usage
error from an unchecked artefact.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

__all__ = [
    "EXIT_NOT_VERIFIED",
    "EXIT_TAMPERED",
    "EXIT_UNCHECKED",
    "EXIT_UNSIGNED",
    "EXIT_VERIFIED",
    "exit_code_for_result",
    "run_verify_command",
]

#: Exit codes for the offline-verification outcome vocabulary (FAR-3146).
EXIT_VERIFIED = 0
EXIT_TAMPERED = 1
EXIT_UNCHECKED = 2
EXIT_UNSIGNED = 3
EXIT_NOT_VERIFIED = 4


def exit_code_for_result(result: Any) -> int:
    """Map a verification result onto the outcome exit-code vocabulary.

    A result that carries an ``outcome`` (the evidence-pack verifier) maps
    through the vocabulary. One that does not (the release-evidence verifier)
    keeps the historic ``0`` valid / ``1`` invalid contract. An unrecognised
    outcome falls back to ``1`` — never ``0`` — so a new or misspelled outcome
    fails closed instead of reading as verified.
    """
    # Imported here, not at module scope, so this shared command module stays
    # click + stdlib on import and never pulls the evidence core (and through it
    # ``farna.settings``) until a verify command actually runs.
    from farna.core.evidence_pack.verify import (
        OUTCOME_NOT_VERIFIED,
        OUTCOME_TAMPERED,
        OUTCOME_UNCHECKED,
        OUTCOME_UNSIGNED,
        OUTCOME_VERIFIED,
    )

    codes = {
        OUTCOME_VERIFIED: EXIT_VERIFIED,
        OUTCOME_TAMPERED: EXIT_TAMPERED,
        OUTCOME_UNCHECKED: EXIT_UNCHECKED,
        OUTCOME_UNSIGNED: EXIT_UNSIGNED,
        OUTCOME_NOT_VERIFIED: EXIT_NOT_VERIFIED,
    }
    outcome = getattr(result, "outcome", None)
    if isinstance(outcome, str):
        return codes.get(outcome, EXIT_TAMPERED)
    return EXIT_VERIFIED if result.valid else EXIT_TAMPERED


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
    verifier: Callable[[dict[str, Any], str], Any],
    formatter: Callable[[Any], str],
) -> None:
    """Read, verify and report one offline artefact, then exit with its outcome code."""
    document = _read_json_object(artefact, artefact_label)
    public_key_pem = _read_public_key(public_key_path)
    result = verifier(document, public_key_pem)
    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo(formatter(result))
    context.exit(exit_code_for_result(result))
