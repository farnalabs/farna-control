"""``farna-control release-evidence`` — build and verify release evidence packs.

Two commands:

* ``release-evidence build`` — decide whether the named signer may sign off an
  explicit git range (``--from-ref``/``--to-ref``), then assemble one release
  pack (a zip) from the product's real records (the runs that served the range's
  tickets and their signed run records, check outcomes, seam-scoped guardrail
  coverage, licence-gate waivers and past sign-off decisions), sign it with the
  instance's Ed25519 key, store it and write it out. A refused sign-off is
  recorded and audit-logged, and nothing is signed.
* ``release-evidence verify <pack.zip> --public-key <key.pem>`` — verify the pack
  using ONLY the artefact and a pre-published Ed25519 public key: no Farna
  Control service, no network, no login, no database. Exits 0 when valid, 1
  otherwise. A bare signed manifest (``release-evidence.json``) verifies too.

The signer and second approver are operator-declared: this command authenticates
nobody. It checks the declared emails against active organisation members.

Import hygiene: module scope is click + stdlib only; the core modules are
imported lazily inside the commands so ``release-evidence verify`` never pulls a
database driver.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from farna.core.release_evidence.service import ReleaseBuildRequest, ReleaseBuildResult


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


async def _run_build(db_url: str, request: ReleaseBuildRequest, signing_key: Callable[[], str]) -> ReleaseBuildResult:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from farna.core.release_evidence.service import build_and_record_release
    from farna.db.background import apply_background_grant

    engine = create_async_engine(db_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            await apply_background_grant(session, request.org_id)
            return await build_and_record_release(session, request, signing_key=signing_key)
    finally:
        await engine.dispose()


def _parse_tickets(values: tuple[str, ...]) -> tuple[str, ...]:
    from farna.core.release_evidence.range import ReleaseRangeError
    from farna.core.release_evidence.service import normalise_declared_tickets

    try:
        return normalise_declared_tickets(values)
    except ReleaseRangeError as exc:
        raise click.ClickException(str(exc)) from exc


@click.group("release-evidence")
def release_evidence() -> None:
    """Build and verify a signed release evidence pack.

    Hand an auditor the exported pack and the pre-published verification key;
    they run ``release-evidence verify <pack.zip> --public-key <key.pem>`` with
    no Farna Control service and no network. Publish the key with
    ``farna-control evidence public-key``.
    """


@release_evidence.command("build")
@click.option("--repo", "repo_path", type=click.Path(path_type=Path), default=Path(), show_default=True, help="Git repository holding the release range.")
@click.option("--from-ref", required=True, help="Range start (tag or commit, exclusive).")
@click.option("--to-ref", required=True, help="Range end (tag or commit, inclusive).")
@click.option("--organisation-id", required=True, help="Organisation whose records the pack covers.")
@click.option("--database-url", default=None, help="Database URL (default: the configured instance database).")
@click.option("--ticket", "tickets", multiple=True, help="Extra ticket id the release covers beyond those named in commits (repeatable).")
@click.option("--run-id", "run_ids", multiple=True, help="Explicit run id to include (repeatable); overrides ref-based selection and bypasses ticket-to-run linking (recorded as a run_id_override note).")
@click.option("--signer", required=True, help="Name of the person signing off the release.")
@click.option("--signer-email", "signer_emails", multiple=True, help="Signer email(s): one must be an active member's account email. Without it the sign-off is refused.")
@click.option("--second-approver", default=None, help="Name of a second, independent approver (needed for an author sign-off under the second_approver policy).")
@click.option("--second-approver-email", "second_emails", multiple=True, help="Second approver email(s): one must be an active member's account email.")
@click.option("--created-at", default=None, help="ISO-8601 creation timestamp (default: now).")
@click.option("--exporter-identity", default=None, help="Identity stamped as the exporter (default: configured or 'farna-control').")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=Path("release-evidence.zip"), show_default=True, help="Where to write the signed release pack.")
def build(**params: Any) -> None:
    """Sign off a git range and build its release evidence pack."""
    from farna.core.evidence_pack.signing import EvidenceSigningError, resolve_signing_key_pem
    from farna.core.release_evidence.pack import ReleasePackError
    from farna.core.release_evidence.range import ReleaseRangeError, build_release_range, collect_git_range
    from farna.core.release_evidence.service import ReleaseBuildRequest
    from farna.core.release_evidence.signoff import Approver
    from farna.settings import get_settings

    repo_path: Path = params["repo_path"]
    from_ref: str = params["from_ref"]
    to_ref: str = params["to_ref"]
    organisation_id: str = params["organisation_id"]
    database_url: str | None = params["database_url"]
    tickets: tuple[str, ...] = params["tickets"]
    run_ids: tuple[str, ...] = params["run_ids"]
    signer: str = params["signer"]
    signer_emails: tuple[str, ...] = params["signer_emails"]
    second_approver: str | None = params["second_approver"]
    second_emails: tuple[str, ...] = params["second_emails"]
    created_at: str | None = params["created_at"]
    exporter_identity: str | None = params["exporter_identity"]
    output: Path = params["output"]

    org_id = _parse_organisation_id(organisation_id)
    explicit_run_ids = _parse_run_ids(run_ids)
    declared_tickets = _parse_tickets(tickets)
    if not signer.strip():
        raise click.ClickException("--signer must not be blank")
    if second_approver is None and second_emails:
        raise click.ClickException("--second-approver-email needs --second-approver")
    if second_approver is not None and not second_approver.strip():
        raise click.ClickException("--second-approver must not be blank")
    try:
        raw_commits = collect_git_range(repo_path, from_ref, to_ref)
        range_ = build_release_range(from_ref, to_ref, raw_commits)
    except ReleaseRangeError as exc:
        raise click.ClickException(str(exc)) from exc

    settings = get_settings()
    request = ReleaseBuildRequest(
        org_id=org_id,
        range_=range_,
        policy=settings.release_signoff_policy,
        signer=Approver(identity=signer, emails=signer_emails),
        second=Approver(identity=second_approver, emails=second_emails) if second_approver is not None else None,
        created_at=created_at or datetime.now(UTC).isoformat(),
        exporter_identity=exporter_identity or settings.evidence_exporter_identity or "farna-control",
        declared_tickets=declared_tickets,
        run_ids=tuple(explicit_run_ids),
    )
    try:
        result = asyncio.run(_run_build(database_url or settings.database_url, request, resolve_signing_key_pem))
    except (EvidenceSigningError, ReleasePackError) as exc:
        raise click.ClickException(str(exc)) from exc
    if result.pack is None:
        raise click.ClickException(f"sign-off refused ({result.decision.reason_code}): {result.decision.detail}. The refusal was recorded as {result.record_id}.")
    output.write_bytes(result.pack)
    click.echo(f"wrote {output} (release {result.record_id}: {len(range_.commits)} commits, {result.ticket_count} tickets, {result.run_count} runs, {result.skipped_count} skipped checks, {result.waiver_count} waivers)")


def _is_zip(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"PK"
    except OSError:
        return False


def _verify_pack(ctx: click.Context, pack_file: Path, public_key_path: Path, as_json: bool) -> None:
    import json

    from farna.core.release_evidence.pack import MAX_PACK_BYTES, ReleasePackVerification, verify_release_pack

    try:
        public_key_pem = public_key_path.read_text(encoding="utf-8")
        with pack_file.open("rb") as handle:
            data = handle.read(MAX_PACK_BYTES + 1)
    except (OSError, UnicodeDecodeError) as exc:
        result = ReleasePackVerification(valid=False, errors=(f"could not read the pack or the public key: {exc}",))
    else:
        result = verify_release_pack(data, public_key_pem=public_key_pem)
    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        click.echo("\n".join(["VALID" if result.valid else "INVALID", *(f"  error: {message}" for message in result.errors)]))
    ctx.exit(0 if result.valid else 1)


@release_evidence.command("verify")
@click.argument("manifest_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--public-key", "public_key_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path), help="PEM file with the pre-published Ed25519 public key.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit the full result as JSON.")
@click.pass_context
def verify(ctx: click.Context, manifest_file: Path, public_key_path: Path, as_json: bool) -> None:
    """Verify a release pack (or a bare manifest) with the public key only.

    Exit codes: 0 verified, 1 did not verify. The release-evidence verifier
    exposes no finer outcome than valid/invalid, so it does not use the
    unchecked/unsigned/outcome-not-verified codes (2-4) the evidence-pack
    verifier reserves.
    """
    if _is_zip(manifest_file):
        _verify_pack(ctx, manifest_file, public_key_path, as_json)
        return

    from farna.cli._verify_command import run_verify_command
    from farna.core.release_evidence.verify import verify_release_manifest

    run_verify_command(
        context=ctx,
        artefact=manifest_file,
        public_key_path=public_key_path,
        as_json=as_json,
        artefact_label="release-evidence manifest",
        verifier=lambda document, key: verify_release_manifest(document, public_key_pem=key),
        formatter=_format_result,
    )
