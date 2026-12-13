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

A file that exists but cannot be used (unparseable JSON, a non-object root, an
unreadable key) is also reported through the outcome path, never as a bare
``1``: the evidence-pack surface reads ``unchecked`` and exits ``2``, while the
release-evidence surface keeps its ``valid=False`` / ``1`` contract. Either way
the specific read error is carried in ``errors`` so an auditor is told the
truth — a truncated download is not tampering.
"""

from __future__ import annotations

import dataclasses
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


class _ArtefactReadError(Exception):
    """A read failure that must read as "could not check", not "tampered".

    Raised while loading the artefact or the public key, before the verifier
    runs. ``run_verify_command`` turns it into the surface's own unusable-input
    result carrying the specific read error, so the exit code comes from the
    outcome mapping. A plain ``click.ClickException`` would exit ``1`` — the
    code that now means specifically ``tampered`` — which would accuse a
    truncated or unreadable download of tampering.
    """


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        # ``ValueError`` covers a malformed document and a value Python's JSON
        # decoder refuses (a >4300-digit integer exceeds the int-string limit);
        # ``RecursionError`` covers a pathologically nested document. Both are a
        # read failure ("could not check"), never a traceback that reads as
        # tampering.
        raise _ArtefactReadError(f"could not read the {label} {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise _ArtefactReadError(f"the {label} root must be a JSON object")
    return document


def _read_public_key(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _ArtefactReadError(f"could not read the public key {path}: {exc}") from exc


def _unreadable_result(
    verifier: Callable[[dict[str, Any], str], Any],
    message: str,
    probe: dict[str, Any],
) -> Any:
    """The verifier's own unusable-input result, carrying *message*.

    A read failure is not a verification verdict, so it must not be dressed as
    one. Asking the verifier how it reports an artefact it cannot check keeps
    each surface's result type, JSON shape and formatter correct without those
    concrete types leaking into this shared module: the evidence-pack surface
    yields an ``unchecked`` outcome (exits ``2``), while the release-evidence
    surface — whose result carries no outcome — keeps its ``valid=False`` /
    ``1`` contract. The verifier is contractually never-raise on unusable
    input, so probing is safe and side-effect free.

    *probe* is the document the verifier reports on. When the artefact itself
    could not be read there is nothing to check, so it is empty. When only the
    public key could not be read the artefact was read fine: passing the real
    document keeps the per-check breakdown honest — the checks that do not need
    the key (files, audit chain, manifest) report their true state instead of
    all reading ``FAILED`` and misleading an auditor.
    """
    probe_result = verifier(probe, "")
    result = dataclasses.replace(probe_result, errors=(message,))
    if hasattr(result, "outcome"):
        # Imported here so the release-evidence path never pulls the evidence
        # core (and through it ``farna.settings``) just to report a read error.
        from farna.core.evidence_pack.verify import OUTCOME_UNCHECKED

        result = dataclasses.replace(result, outcome=OUTCOME_UNCHECKED)
    return result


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
    try:
        document = _read_json_object(artefact, artefact_label)
    except _ArtefactReadError as exc:
        result = _unreadable_result(verifier, str(exc), probe={})
    else:
        try:
            public_key_pem = _read_public_key(public_key_path)
        except _ArtefactReadError as exc:
            # The artefact read fine; probe with it so only the checks that
            # genuinely depend on the missing key report as not done.
            result = _unreadable_result(verifier, str(exc), probe=document)
        else:
            result = verifier(document, public_key_pem)
    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo(formatter(result))
    context.exit(exit_code_for_result(result))
