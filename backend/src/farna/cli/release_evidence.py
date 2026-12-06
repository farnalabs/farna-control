"""``farna-control release-evidence`` — build and verify release evidence (FAR-2936).

Two commands:

* ``release-evidence build`` — build a signed release-evidence manifest for an
  explicit git range (``--from-ref``/``--to-ref``), reading the product's real
  records (the runs that served the range's tickets, their eval outcomes, their
  seam-scoped guardrail coverage, and the licence-gate waivers), and sign it with
  the instance's Ed25519 key. The export is the manifest envelope plus signature
  and published key.
* ``release-evidence verify <manifest.json> --public-key <key.pem>`` — verify the
  manifest using ONLY the artefact and a pre-published Ed25519 public key: no
  Farna Control service, no network, no login, no database. Exits 0 when valid,
  1 otherwise.

Import hygiene: module scope is click + stdlib only; the core modules are
imported lazily inside the commands so ``release-evidence verify`` never pulls a
database driver or a Settings instance.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from farna.core.release_evidence.collect import CollectedReleaseRecords


def _format_result(result: Any) -> str:
    status = {True: "ok", False: "FAILED"}
    lines = [
        "VALID" if result.valid else "INVALID",
        f"  structure:  {status[result.structure_ok]}",
        f"  authorship: {status[result.authorship_ok]}",
    ]
    lines.extend(f"  error: {message}" for message in result.errors)
    return "\n".join(lines)


def _parse_organisation_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise click.ClickException(f"--organisation-id is not a UUID: {value!r}") from exc


def _parse_run_ids(values: tuple[str, ...]) -> list[uuid.UUID]:
    parsed: list[uuid.UUID] = []
    for value in values:
        try:
            parsed.append(uuid.UUID(value))
        except ValueError as exc:
            raise click.ClickException(f"--run-id is not a UUID: {value!r}") from exc
    return parsed


async def _collect(db_url: str, org_id: uuid.UUID, tickets: list[str], run_ids: list[uuid.UUID]) -> CollectedReleaseRecords:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from farna.core.release_evidence.collect import collect_release_records
    from farna.db.background import apply_background_grant

    engine = create_async_engine(db_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await apply_background_grant(session, org_id)
            return await collect_release_records(session, org_id=org_id, tickets=tickets, explicit_run_ids=run_ids)
    finally:
        await engine.dispose()


@click.group("release-evidence")
def release_evidence() -> None:
    """Build and verify a signed release-evidence manifest.

    Hand an auditor the exported manifest and the pre-published verification key;
    they run ``release-evidence verify <manifest.json> --public-key <key.pem>``
    with no Farna Control service and no network. Publish the key with
    ``farna-control evidence public-key``.
    """


@release_evidence.command("build")
@click.option("--repo", "repo_path", type=click.Path(path_type=Path), default=Path(), show_default=True, help="Git repository holding the release range.")
@click.option("--from-ref", required=True, help="Range start (tag or commit, exclusive).")
@click.option("--to-ref", required=True, help="Range end (tag or commit, inclusive).")
@click.option("--organisation-id", required=True, help="Organisation whose records the manifest covers.")
@click.option("--database-url", default=None, help="Database URL (default: the configured instance database).")
@click.option("--run-id", "run_ids", multiple=True, help="Explicit run id to include (repeatable); overrides ref-based selection.")
@click.option("--signer", required=True, help="Identity of the person signing the release.")
@click.option("--signer-email", "signer_emails", multiple=True, help="Signer email(s) used to record whether they authored a change in the window.")
@click.option("--created-at", default=None, help="ISO-8601 creation timestamp (default: now).")
@click.option("--exporter-identity", default=None, help="Identity stamped as the exporter (default: configured or 'farna-control').")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=Path("release-evidence.json"), show_default=True, help="Where to write the signed manifest.")
def build(
    repo_path: Path,
    from_ref: str,
    to_ref: str,
    organisation_id: str,
    database_url: str | None,
    run_ids: tuple[str, ...],
    signer: str,
    signer_emails: tuple[str, ...],
    created_at: str | None,
    exporter_identity: str | None,
    output: Path,
) -> None:
    """Build and sign a release-evidence manifest for a git range."""
    from farna.core.evidence_pack.signing import EvidenceSigningError, resolve_signing_key_pem
    from farna.core.release_evidence import (
        EvidenceGap,
        ReleaseRangeError,
        build_release_evidence,
        build_release_range,
        build_signoff,
        collect_git_range,
        encode_release_evidence,
    )
    from farna.settings import get_settings

    org_id = _parse_organisation_id(organisation_id)
    explicit_run_ids = _parse_run_ids(run_ids)
    try:
        raw_commits = collect_git_range(repo_path, from_ref, to_ref)
        range_ = build_release_range(from_ref, to_ref, raw_commits)
    except ReleaseRangeError as exc:
        raise click.ClickException(str(exc)) from exc

    resolved_created_at = created_at or datetime.now(UTC).isoformat()
    signoff = build_signoff(signer_identity=signer, signer_emails=signer_emails, range_=range_, signed_at=resolved_created_at)
    gaps: list[EvidenceGap] = [EvidenceGap("signer_authorship", "no signer email was supplied; authorship in the window could not be evaluated.")] if not signoff.signer_emails else []

    db_url = database_url or get_settings().database_url
    records = asyncio.run(_collect(db_url, org_id, list(range_.tickets()), explicit_run_ids))
    gaps.extend(records.gaps)

    settings = get_settings()
    resolved_exporter = exporter_identity or settings.evidence_exporter_identity or "farna-control"
    try:
        private_key_pem = resolve_signing_key_pem()
    except EvidenceSigningError as exc:
        raise click.ClickException(str(exc)) from exc
    envelope = build_release_evidence(
        organisation_id=str(org_id),
        exporter_identity=resolved_exporter,
        created_at=resolved_created_at,
        range_=range_,
        runs=records.runs,
        eval_outcomes=records.eval_outcomes,
        skipped_checks=records.skipped_checks,
        waivers=records.waivers,
        gaps=gaps,
        signoff=signoff,
        private_key_pem=private_key_pem,
    )
    output.write_bytes(encode_release_evidence(envelope))
    click.echo(f"wrote {output} ({len(range_.commits)} commits, {len(range_.tickets())} tickets, {len(records.runs)} runs, {len(records.skipped_checks)} skipped checks, {len(records.waivers)} waivers)")


@release_evidence.command("verify")
@click.argument("manifest_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--public-key", "public_key_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path), help="PEM file with the pre-published Ed25519 public key.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the full result as JSON.")
@click.pass_context
def verify(ctx: click.Context, manifest_file: Path, public_key_path: Path, as_json: bool) -> None:
    """Verify MANIFEST_FILE against the pre-published public key (artefact + key only)."""
    from farna.core.release_evidence.verify import verify_release_manifest

    try:
        document = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"could not read the release-evidence manifest {manifest_file}: {exc}") from exc
    if not isinstance(document, dict):
        raise click.ClickException("the release-evidence manifest root must be a JSON object")
    try:
        public_key_pem = public_key_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise click.ClickException(f"could not read the public key {public_key_path}: {exc}") from exc

    result = verify_release_manifest(document, public_key_pem=public_key_pem)
    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo(_format_result(result))
    ctx.exit(0 if result.valid else 1)
