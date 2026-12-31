"""``farna-control evidence`` — offline verification of evidence packs (FAR-1697).

Two commands:

* ``farna-control evidence verify <pack.json> --public-key <key.pem>`` — verify a pack
  using ONLY the artefact and a pre-published Ed25519 public key: re-verifies
  the signature (authorship), re-derives every file digest, and re-verifies the
  embedded audit chain. The manifest's `pack_version` (and the pack envelope's,
  when present) is enforced: it must be a string in the supported set (currently
  `"1"`). For a signed pack, an unsupported or non-string version is refused as
  `2` unchecked; an unsigned pack (no non-empty signature value) reads `3`
  unsigned first, even when its version is unsupported. The exit code follows
  the outcome: 0 verified, 1 tampered, 2 unchecked (including an unsupported or
  non-string pack format version on a signed pack), 3 unsigned, 4 outcome not
  verified (see the command help).
* ``farna-control evidence public-key`` — print the instance's verification key (the
  same key published by the admin verification-key endpoint and embedded in
  every exported pack). On a native install the launcher mints this key on first
  boot; this command reads it from the data dir's 0600 ``config.env`` when the
  process environment does not carry it. In a container image that sets
  ``FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR``, it also works from a ``docker compose
  exec`` shell by discovering the minted key in the advertised directory.

To hand a pack to an outside auditor, publish the key once and give them the two
commands::

    farna-control evidence public-key --data-dir <data-dir> > verification-key.pem
    farna-control evidence verify <pack.json> --public-key verification-key.pem

IMPORT HYGIENE: module scope is click + stdlib only; the core evidence module
is imported lazily inside the commands, so ``farna-control evidence verify`` never
needs a database, Redis or a Settings instance — it is genuinely offline.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from farna.core.evidence_pack import OfflineVerificationResult

_CONFIG_ENV_FILENAME = "config.env"
_INLINE_KEY_ENV = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY"
_KEY_FILE_ENV = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE"
_MINT_KEY_DIR_ENV = "FARNA_CONTROL_EVIDENCE_KEY_DIR"
_CLI_KEY_DIR_ENV = "FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR"


def _private_key_from_container_key_dir() -> str | None:
    """Read a minted key from the directory a container image advertises.

    The container entrypoints export the key-file PATH into PID 1's environment,
    which a ``docker compose exec`` shell does not inherit. The images set
    ``FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR`` so this read-only command can still
    find the minted key from the mounted evidence directory. A missing file
    yields ``None`` (the caller then reports the configured-key error); an
    unreadable file is a real operator error and is surfaced.
    """
    from farna.launcher.evidence_key import EVIDENCE_SIGNING_KEY_FILENAME

    key_dir = os.environ.get(_MINT_KEY_DIR_ENV) or os.environ.get(_CLI_KEY_DIR_ENV)
    if not key_dir:
        return None
    path = Path(key_dir) / EVIDENCE_SIGNING_KEY_FILENAME
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise click.ClickException(f"could not read the evidence signing key file {str(path)!r}: {exc}") from exc


def _format_result(result: OfflineVerificationResult) -> str:
    """Render an offline verification result for a human (non-JSON output).

    The first line stays ``VALID``/``INVALID`` (the documented machine-readable
    contract), but the outcome is also stated in plain words on its own line so
    a non-verified result carries a reason. That matters most for
    ``outcome_not_verified``: every individual check can be ``ok`` while the
    pack's own signed audit chain declares the evidence unverified, which
    without this line reads as an unexplained ``INVALID`` (FAR-3146).
    """
    from farna.core.evidence_pack.verify import (
        OUTCOME_NOT_VERIFIED,
        OUTCOME_TAMPERED,
        OUTCOME_UNCHECKED,
        OUTCOME_UNSIGNED,
        OUTCOME_VERIFIED,
    )

    descriptions = {
        OUTCOME_VERIFIED: ("verified", "the pack is intact and its evidence is verified"),
        OUTCOME_TAMPERED: ("tampered", "a value contradicts the signed manifest"),
        OUTCOME_UNCHECKED: ("unchecked", "verification could not be completed on this input"),
        OUTCOME_UNSIGNED: ("unsigned", "the artefact carries no signature"),
        OUTCOME_NOT_VERIFIED: (
            "not verified",
            "integrity is intact, but the pack's signed audit chain does not declare the evidence verified",
        ),
    }
    label, reason = descriptions.get(
        result.outcome,
        (result.outcome or "unknown", "the verification outcome is not recognised"),
    )
    status = {True: "ok", False: "FAILED"}
    lines = [
        "VALID" if result.valid else "INVALID",
        f"  outcome:     {label} - {reason}",
        f"  authorship:  {status[result.authorship_ok]}",
        f"  files:       {status[result.files_ok]}",
        f"  audit chain: {status[result.chain_ok]}",
        f"  manifest:    {status[result.manifest_ok]}",
    ]
    if result.exclusion_manifest:
        note = result.exclusion_manifest.get("note")
        lines.append(f"  exclusions:   signed manifest present; {note}")
    exclusion_degraded = result.exclusion_manifest.get("capture_degraded") is True if result.exclusion_manifest else False
    if result.capture_degraded is True or exclusion_degraded:
        degraded_note = result.capture_degraded_note
        if not degraded_note and result.exclusion_manifest:
            degraded_note = result.exclusion_manifest.get("degraded_note")
        if not isinstance(degraded_note, str) or not degraded_note:
            degraded_note = "the run record is capture-degraded and is not complete"
        lines.append(f"  capture degraded: yes - {degraded_note}")
    if result.redaction:
        # A hostile or tampered descriptor can carry any value here; a formatter
        # must never traceback on it. Join the rule set only when it is a
        # list/tuple, and show the count only when it is a real int (not a bool).
        rule_set = result.redaction.get("rule_set")
        rule_set_text = ", ".join(map(str, rule_set)) if isinstance(rule_set, (list, tuple)) else ""
        event_count = result.redaction.get("redacted_event_count")
        count = event_count if isinstance(event_count, int) and not isinstance(event_count, bool) else 0
        lines.append(f"  redaction:   applied (rule set: {rule_set_text}; {count} event(s); chain re-derived over redacted events - proves integrity of the redacted set, not linkage to the unredacted source)")
    lines.extend(f"  error: {message}" for message in result.errors)
    return "\n".join(lines)


def _read_config_env(data_dir: Path) -> dict[str, str]:
    """Read the launcher's pinned ``config.env`` (single-line values only).

    An absent or unreadable file yields an empty mapping — the caller then
    reports the "no key configured" error instead of treating "no config" as a
    key. Blank lines and ``#`` comments are ignored and quotes stripped, matching
    the launcher's own dotenv handling.
    """
    try:
        text = (data_dir / _CONFIG_ENV_FILENAME).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and value:
            values.setdefault(key, value)
    return values


def _default_data_dir() -> Path | None:
    """The native launcher data dir, or ``None`` when this host has none.

    ``evidence public-key`` must also work in a container (no launcher, no data
    dir), so a resolution failure degrades to ``None`` rather than erroring: the
    caller then falls back to the configured-key error.
    """
    try:
        from farna.launcher.entry import default_data_dir

        return default_data_dir()
    except (ImportError, OSError, RuntimeError):
        return None


def _private_key_from_data_dir(data_dir: Path | None) -> str | None:
    """Resolve a PEM private key from the launcher data dir, if one is there."""
    resolved = data_dir if data_dir is not None else _default_data_dir()
    if resolved is None:
        return None
    values = _read_config_env(resolved)
    inline = values.get(_INLINE_KEY_ENV)
    if inline:
        return inline
    key_file = values.get(_KEY_FILE_ENV)
    if not key_file:
        return None
    try:
        return Path(key_file).read_text(encoding="utf-8")
    except OSError as exc:
        raise click.ClickException(f"could not read the evidence signing key file {key_file!r}: {exc}") from exc


@click.group("evidence")
def evidence() -> None:
    """Verify offline-verifiable evidence packs and publish the verification key.

    Publish the key for an auditor with ``evidence public-key`` and have them run
    ``evidence verify <pack.json> --public-key <key.pem>`` — no Farna Control
    service, no network and no login is needed. Container images that set
    ``FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR`` also support this command from a
    ``docker compose exec`` shell.
    """


@evidence.command("verify")
@click.argument("pack", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--public-key",
    "public_key_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="PEM file with the pre-published Ed25519 public key.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the full result as JSON.")
@click.pass_context
def verify(ctx: click.Context, pack: Path, public_key_path: Path, as_json: bool) -> None:
    """Verify PACK against the pre-published public key (artefact + key only).

    The signed manifest's `pack_version` (and the pack envelope's, when present)
    is enforced: it must be a string in the supported set (currently `"1"`). An
    unsupported or non-string version on a signed pack is refused as `2`
    unchecked (verification could not be completed under the rules this build
    knows), never `verified`. An unsigned pack is classified first and reads
    `3` unsigned even when its version is unsupported.

    The exit code follows the verification outcome: 0 verified, 1 tampered (a
    value contradicts the signed pack), 2 unchecked (verification could not be
    completed on this input, including an unsupported or non-string pack format
    version on a signed pack), 3 unsigned (the pack carries no signature), 4
    outcome not verified (integrity intact, but its signed audit chain does not
    declare the evidence verified). Click also exits 2 for a usage error, which
    is raised before verification runs; read stderr to tell the two apart.
    """
    from farna.cli._verify_command import run_verify_command
    from farna.core.evidence_pack import verify_evidence_pack

    run_verify_command(
        context=ctx,
        artefact=pack,
        public_key_path=public_key_path,
        as_json=as_json,
        artefact_label="evidence pack",
        verifier=lambda document, key: verify_evidence_pack(document, public_key_pem=key),
        formatter=_format_result,
    )


@evidence.command("public-key")
@click.option(
    "--data-dir",
    "data_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Native launcher data dir (default: the per-OS launcher root, when one exists).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit as JSON.")
def public_key(data_dir: Path | None, as_json: bool) -> None:
    """Print the instance's Ed25519 evidence verification key (PEM).

    Reads the configured key first (environment / Settings); on a native install
    with no environment key it reads the key the launcher minted on first boot
    from the data dir's 0600 ``config.env``. A container image that sets
    ``FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR`` also works here (the compose and
    all-in-one images do), so it can be run from a ``docker compose exec``
    shell. Only the PUBLIC key is printed — the private key is never read out to
    stdout.
    """
    from farna.core.evidence_pack import (
        EvidenceSigningError,
        configured_public_key_pem,
        key_fingerprint,
        public_key_pem_from_private,
    )

    try:
        public_key_pem = configured_public_key_pem()
    except EvidenceSigningError as configured_error:
        private_pem = _private_key_from_data_dir(data_dir)
        if private_pem is None and data_dir is None:
            # A container image has no launcher data dir; discover the minted key
            # from the directory the image advertises. An explicit --data-dir is
            # authoritative and never falls through to this.
            private_pem = _private_key_from_container_key_dir()
        if private_pem is None:
            raise click.ClickException(str(configured_error)) from configured_error
        try:
            public_key_pem = public_key_pem_from_private(private_pem)
        except (TypeError, ValueError) as exc:
            # A malformed data-dir key (e.g. a half-written or non-Ed25519 PEM)
            # is an operator error to report, not a traceback to leak.
            raise click.ClickException(f"the evidence signing key in the data dir is not a usable Ed25519 private key: {exc}") from exc
    if as_json:
        click.echo(
            json.dumps(
                {
                    "algorithm": "ed25519",
                    "public_key_pem": public_key_pem,
                    "key_id": key_fingerprint(public_key_pem),
                },
                sort_keys=True,
            )
        )
        return
    click.echo(public_key_pem, nl=False)
