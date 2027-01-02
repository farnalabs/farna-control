from __future__ import annotations

import argparse
import math
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from farna.db import alignment

ACK_ENV: Final[str] = "FARNA_CONTROL_UPGRADE_BACKUP_ACK"
_ACK_KEYS: Final[frozenset[str]] = frozenset({"backup", "release", "backed_up_at"})
_TIMESTAMP_EXPECTED: Final[str] = "an ISO-8601 timestamp with an explicit UTC offset (converted to UTC), for example 2027-01-01T06:58:34Z"
_FRESHNESS_WINDOW: Final[timedelta] = timedelta(hours=24)
_FUTURE_SKEW_TOLERANCE: Final[timedelta] = timedelta(minutes=5)
_OWNER_LABELS: Final[dict[str, str]] = {
    "fly-release": "The Fly [release] command",
    "railway-boot": "The backend boot entrypoint (backend/entrypoint.sh)",
    "all-in-one-boot": "The all-in-one container entrypoint (deploy/supervisor/entrypoint.sh)",
}
_OWNER_SET_INSTRUCTIONS: Final[dict[str, str]] = {
    "fly-release": ("  flyctl secrets set FARNA_CONTROL_UPGRADE_BACKUP_ACK='backup=<backup-reference>;release={release};backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, e.g. 2027-01-01T06:58:34Z>' -a <fly-app>\n  then re-run the deploy (flyctl deploy)."),
    "railway-boot": (
        "  set FARNA_CONTROL_UPGRADE_BACKUP_ACK='backup=<backup-reference>;release={release};backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, e.g. 2027-01-01T06:58:34Z>'\n  in the deployment environment (Railway service Variables, or your container environment), then redeploy."
    ),
    "all-in-one-boot": ("  set FARNA_CONTROL_UPGRADE_BACKUP_ACK='backup=<backup-reference>;release={release};backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, e.g. 2027-01-01T06:58:34Z>'\n  in the container environment, then restart the container."),
}


class GateError(ValueError):
    pass


@dataclass(frozen=True)
class Ack:
    backup: str
    release: str
    backed_up_at: datetime


def _redact(value: str) -> str:
    return re.sub(r"(://)[^/@]+@", r"\1***@", value)


def _split_ack_part(raw_part: str) -> tuple[str, str]:
    part = raw_part.strip()
    if not part:
        raise GateError("the acknowledgement contains an empty field")
    if "=" not in part:
        raise GateError(f"field {_redact(part)!r} is not key=value")
    key, raw_value = part.split("=", 1)
    key = key.strip()
    if key not in _ACK_KEYS:
        raise GateError(f"unknown acknowledgement key {_redact(key)!r} (expected backup, release, backed_up_at)")
    return key, raw_value


def _parse_ack_fields(value: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for raw_part in value.split(";"):
        key, raw_value = _split_ack_part(raw_part)
        if key in fields:
            raise GateError(f"duplicate acknowledgement key {key!r}")
        parsed_value = raw_value.strip()
        if not parsed_value:
            raise GateError(f"acknowledgement key {key!r} is empty")
        fields[key] = parsed_value
    return fields


def _concrete_value(value: str, message: str) -> str:
    if "<" in value or ">" in value:
        raise GateError(message)
    return value


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _whole_seconds(delta: timedelta) -> timedelta:
    return timedelta(seconds=math.ceil(delta.total_seconds()))


def _parse_backed_up_at(raw: str) -> datetime:
    raw = _concrete_value(
        raw,
        f"backed_up_at is still the placeholder text; give the backup's completion time as {_TIMESTAMP_EXPECTED}",
    )
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise GateError(f"backed_up_at {_redact(raw)!r} is not a valid ISO-8601 timestamp; give the backup's completion time as {_TIMESTAMP_EXPECTED}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise GateError(f"backed_up_at {_redact(raw)!r} has no timezone offset; give the backup's completion time as {_TIMESTAMP_EXPECTED}")
    return parsed.astimezone(UTC)


def parse_ack(value: str | None) -> Ack:
    if value is None or not value.strip():
        raise GateError(f"{ACK_ENV} is not set")
    fields = _parse_ack_fields(value)
    missing = sorted(_ACK_KEYS - fields.keys())
    if missing:
        raise GateError(f"the acknowledgement is missing required key(s): {', '.join(missing)}")
    backup = _concrete_value(
        fields["backup"],
        "the backup reference is still the placeholder text; name the actual backup path, archive or provider backup id",
    )
    release = _concrete_value(
        fields["release"],
        "the release is still the placeholder text; name the actual target release version",
    )
    backed_up_at = _parse_backed_up_at(fields["backed_up_at"])
    return Ack(backup=backup, release=release, backed_up_at=backed_up_at)


def check_freshness(ack: Ack, *, now: datetime | None = None) -> None:
    reference = now if now is not None else datetime.now(UTC)
    if reference.tzinfo is None or reference.utcoffset() is None:
        raise TypeError("the freshness reference clock must be a timezone-aware datetime")
    age = reference.astimezone(UTC) - ack.backed_up_at
    if age < -_FUTURE_SKEW_TOLERANCE:
        raise GateError(f"the backup timestamp {_format_utc(ack.backed_up_at)} is {_whole_seconds(-age)} in the future, beyond the 5-minute clock-skew tolerance; check the system clock and set backed_up_at to the backup's completion time in UTC")
    if age > _FRESHNESS_WINDOW:
        raise GateError(f"the backup timestamp {_format_utc(ack.backed_up_at)} is {_whole_seconds(age)} old, beyond the 24-hour freshness window (stale); take a fresh backup and set backed_up_at to the backup's completion time in UTC")


def migration_state(
    db_revisions: frozenset[str],
    *,
    code_heads: frozenset[str],
    known_revisions: frozenset[str],
) -> str:
    if not db_revisions:
        return "pristine"
    if db_revisions == code_heads:
        return "at_head"
    if db_revisions - known_revisions:
        return "ahead"
    return "pending"


def target_release() -> str:
    configured = os.environ.get("FARNA_CONTROL_VERSION", "").strip()
    if configured:
        return configured
    try:
        resolved = alignment.app_version().strip()
    except Exception as exc:
        raise GateError(f"could not resolve the target release version ({type(exc).__name__}: {_redact(str(exc))})") from exc
    if not resolved:
        raise GateError("the target release version could not be resolved")
    return resolved


def _blocked_message(
    *,
    owner: str,
    reason: str,
    db_revisions: frozenset[str],
    expected_release: str,
    expected_heads: frozenset[str],
) -> str:
    heads = ",".join(sorted(expected_heads))
    database = ",".join(sorted(db_revisions)) or "<none recorded>"
    label = _OWNER_LABELS[owner]
    set_instructions = _OWNER_SET_INSTRUCTIONS[owner].format(release=expected_release)
    return (
        f"FATAL: {label} is about to apply a schema-changing migration and cannot proceed: {reason}.\n"
        f"  Database revision(s): {database}\n"
        f"  This image migrates to head: {heads}\n"
        f"  Target release: {expected_release}\n"
        "No migration has been applied and the deploy must stop here.\n"
        "\n"
        "Take a recovery point first (out-of-band, as the database owner):\n"
        '  pg_dump "$DATABASE_ADMIN_URL" -Fc -f "pre-upgrade-$(date +%Y%m%d-%H%M%S).dump"\n'
        "  (use the synchronous postgresql:// form if DATABASE_ADMIN_URL carries postgresql+asyncpg://)\n"
        '  pg_restore --list "pre-upgrade-<timestamp>.dump" > /dev/null\n'
        '  or: farna-control backup --db-url "$DATABASE_ADMIN_URL" --output-dir "<off-host-path>/pre-upgrade-$(date +%Y%m%d-%H%M%S)"\n'
        "A provider-managed database backup (Fly Postgres WAL backups - enable with `fly postgres backup enable`, cadence set with "
        "`fly postgres backup config update --full-backup-frequency 24h`, listed by `fly postgres backup list`; Fly Managed Postgres; "
        "Railway Postgres) is also a valid recovery point; record the newest DONE backup's id as the backup "
        "reference and its completion time in UTC as backed_up_at.\n"
        "\n"
        f"Then acknowledge THIS release and a backup at most 24 hours old, and re-run the deploy:\n"
        f'  export {ACK_ENV}="backup=<backup-reference>;release={expected_release};backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, e.g. 2027-01-01T06:58:34Z>"\n'
        f"{set_instructions}\n"
        f"The acknowledgement is bound to release {expected_release} and to a backup at most 24 hours old; an old {ACK_ENV} copied from a different schema-changing release or naming a stale backup is rejected."
    )


def _evaluate(owner: str) -> int:
    try:
        database_url = alignment.database_url_from_env()
        if not database_url:
            raise GateError("no DATABASE_ADMIN_URL or DATABASE_URL is configured")
        head = alignment.release_head()
        if not head:
            raise GateError("the image's migration tree declares no head")
        code_heads = frozenset({head})
        known_revisions = frozenset(alignment.release_revision_ids())
        db_revisions = alignment.read_database_revisions(database_url)
    except Exception as exc:
        sys.stderr.write(f"FATAL: the migration backup gate could not determine whether a migration is pending ({type(exc).__name__}: {_redact(str(exc))}); refusing to apply a migration without a verified recovery point.\n")
        return 1

    state = migration_state(db_revisions, code_heads=code_heads, known_revisions=known_revisions)
    if state != "pending":
        sys.stdout.write(f"Migration backup gate: no schema-changing migration pending ({state}); database revision(s) {','.join(sorted(db_revisions)) or '<none>'} against image head {','.join(sorted(code_heads))}; acknowledgement not required.\n")
        return 0

    expected_release = ""
    try:
        expected_release = target_release()
        ack = parse_ack(os.environ.get(ACK_ENV))
        if ack.release != expected_release:
            raise GateError(f"the acknowledgement names release {_redact(ack.release)!r} but this image is target release {expected_release!r} (stale)")
        check_freshness(ack)
    except GateError as exc:
        sys.stderr.write(
            _blocked_message(
                owner=owner,
                reason=str(exc),
                db_revisions=db_revisions,
                expected_release=expected_release or "unknown",
                expected_heads=code_heads,
            )
            + "\n"
        )
        return 1

    sys.stdout.write(f"Migration backup gate: schema-changing migration pending; backup acknowledgement accepted: backup={_redact(ack.backup)};release={expected_release};backed_up_at={_format_utc(ack.backed_up_at)}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gate a schema-changing migration on an explicit backup acknowledgement.")
    parser.add_argument("--owner", choices=sorted(_OWNER_LABELS), required=True)
    args = parser.parse_args(argv)
    return _evaluate(args.owner)


if __name__ == "__main__":
    raise SystemExit(main())
