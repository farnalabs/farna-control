from __future__ import annotations

import os
import runpy
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from farna.db import alignment
from farna.launcher import backup_gate as gate

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FLY_RELEASE = _REPO_ROOT / "deploy" / "fly" / "release.sh"
_BACKEND_ENTRYPOINT = _REPO_ROOT / "backend" / "entrypoint.sh"
_SUPERVISOR_ENTRYPOINT = _REPO_ROOT / "deploy" / "supervisor" / "entrypoint.sh"
_SRC = _REPO_ROOT / "backend" / "src"

_ANCHOR = datetime(2027, 1, 1, 6, 58, 34, tzinfo=UTC)
_STALE_TIMESTAMP = "2020-01-01T00:00:00Z"


def _head() -> str:
    head = alignment.release_head()
    assert head
    return str(head)


def _older_revision() -> str:
    candidates = sorted(alignment.release_revision_ids() - {_head()})
    assert candidates
    return candidates[0]


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _fresh_timestamp() -> str:
    return _iso_utc(datetime.now(UTC))


def _ack(
    *,
    backup: str = "/backups/pre-upgrade.dump",
    release: str = "0.4.9",
    backed_up_at: str | None = None,
) -> str:
    timestamp = _fresh_timestamp() if backed_up_at is None else backed_up_at
    return f"backup={backup};release={release};backed_up_at={timestamp}"


def _ack_for_timestamp(timestamp: datetime) -> gate.Ack:
    return gate.parse_ack(_ack(backed_up_at=_iso_utc(timestamp)))


def _assert_freshness_accepted(ack: gate.Ack, *, now: datetime) -> None:
    """Assert ``check_freshness`` accepts the acknowledgement at ``now``.

    ``check_freshness`` returns nothing, so acceptance is proved by the call not
    raising. A rejection is reported with the reference clock it was judged at,
    so a regression names the boundary that moved.
    """
    try:
        gate.check_freshness(ack, now=now)
    except gate.GateError as exc:
        pytest.fail(f"expected the backup to be accepted at {_iso_utc(now)}, but the gate rejected it: {exc}")


def _write_sqlite(tmp_path: Path, revisions: set[str], *, create_table: bool = True) -> str:
    database = tmp_path / "gate.sqlite3"
    connection = sqlite3.connect(database)
    try:
        if create_table:
            connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
            connection.executemany("INSERT INTO alembic_version (version_num) VALUES (?)", [(rev,) for rev in sorted(revisions)])
            connection.commit()
    finally:
        connection.close()
    return f"sqlite:///{database}"


def _run_gate(
    tmp_path: Path,
    *,
    database_url: str,
    owner: str = "fly-release",
    ack: str | None = None,
    release: str = "0.4.9",
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path / "home"),
        "DATABASE_URL": database_url,
        "FARNA_CONTROL_VERSION": release,
        "PYTHONPATH": str(_SRC),
    }
    if ack is not None:
        env[gate.ACK_ENV] = ack
    return subprocess.run(  # noqa: S603 - fixed argv, the shipped helper under test
        [sys.executable, "-m", "farna.launcher.backup_gate", "--owner", owner],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _in_process(
    monkeypatch: pytest.MonkeyPatch,
    *,
    revisions: frozenset[str],
    ack: str | None = None,
    release_env: str | None = "0.4.9",
    owner: str = "fly-release",
) -> int:
    monkeypatch.setattr(gate.alignment, "database_url_from_env", lambda: "postgresql://db")
    monkeypatch.setattr(gate.alignment, "release_head", lambda: "head")
    monkeypatch.setattr(gate.alignment, "release_revision_ids", lambda: {"head", "older"})
    monkeypatch.setattr(gate.alignment, "read_database_revisions", lambda _url: revisions)
    monkeypatch.setattr(gate.alignment, "app_version", lambda: "0.4.9")
    if release_env is None:
        monkeypatch.delenv("FARNA_CONTROL_VERSION", raising=False)
    else:
        monkeypatch.setenv("FARNA_CONTROL_VERSION", release_env)
    if ack is None:
        monkeypatch.delenv(gate.ACK_ENV, raising=False)
    else:
        monkeypatch.setenv(gate.ACK_ENV, ack)
    return gate.main(["--owner", owner])


def test_parse_ack_accepts_the_documented_shape() -> None:
    parsed = gate.parse_ack("backup=/backups/pre.dump;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z")
    assert parsed.backup == "/backups/pre.dump"
    assert parsed.release == "0.4.9"
    assert parsed.backed_up_at == datetime(2027, 1, 1, 6, 58, 34, tzinfo=UTC)


def test_parse_ack_converts_an_offset_timestamp_to_utc() -> None:
    parsed = gate.parse_ack("backup=/backups/pre.dump;release=0.4.9;backed_up_at=2027-01-01T08:58:34+02:00")
    assert parsed.backed_up_at == datetime(2027, 1, 1, 6, 58, 34, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "fragment"),
    [
        (None, "is not set"),
        ("", "is not set"),
        ("backup=x;release=0.4.9", "missing required key"),
        ("backup=<backup-reference>;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z", "placeholder"),
        ("backup=x;release=<version>;backed_up_at=2027-01-01T06:58:34Z", "placeholder"),
        ("backup=x;release=0.4.9;backed_up_at=<backed-up-at>", "placeholder"),
        ("backup=x;release=0.4.9;backed_up_at=<only", "placeholder"),
        ("backup=x;release=0.4.9;backed_up_at=only>", "placeholder"),
        ("backup=x;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z;extra=y", "unknown acknowledgement key"),
        ("backup=x;release=0.4.9;head=abc", "unknown acknowledgement key"),
        ("backup=x;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z;head=abc", "unknown acknowledgement key"),
        ("backup=x;backup=y;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z", "duplicate acknowledgement key"),
        ("backup=x;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z;backed_up_at=2027-01-01T06:58:34Z", "duplicate acknowledgement key"),
        ("backup=x;release=;backed_up_at=2027-01-01T06:58:34Z", "is empty"),
        ("backup=x;release=0.4.9;backed_up_at=", "is empty"),
        ("backup=x;release=0.4.9;backed_up_at=2027-01-01T06:58:34", "has no timezone offset"),
        ("backup=x;release=0.4.9;backed_up_at=yesterday", "not a valid ISO-8601 timestamp"),
        ("backup=x;;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z", "contains an empty field"),
    ],
    ids=[
        "unset",
        "empty",
        "missing-key",
        "backup-placeholder",
        "release-placeholder",
        "timestamp-placeholder",
        "timestamp-angle-bracket-open-only",
        "timestamp-angle-bracket-close-only",
        "unknown-key",
        "head-key-rejected",
        "head-key-with-new-shape-rejected",
        "duplicate-key",
        "duplicate-timestamp-key",
        "empty-release",
        "empty-timestamp",
        "naive-timestamp",
        "unparseable-timestamp",
        "empty-field",
    ],
)
def test_parse_ack_rejects_malformed_or_placeholder_values(value: str | None, fragment: str) -> None:
    with pytest.raises(gate.GateError, match=fragment):
        gate.parse_ack(value)


@pytest.mark.parametrize("raw", ["<only", "only>"])
def test_parse_ack_backed_up_at_placeholder_names_field_and_expected_form(raw: str) -> None:
    with pytest.raises(gate.GateError) as exc_info:
        gate.parse_ack(_ack(backed_up_at=raw))
    message = str(exc_info.value)
    assert "backed_up_at" in message
    assert "explicit UTC offset" in message
    assert "converted to UTC" in message


def test_parse_ack_redacts_credentials_in_a_malformed_field() -> None:
    with pytest.raises(gate.GateError) as exc_info:
        gate.parse_ack("postgresql://user:supersecret@host/db")
    assert "supersecret" not in str(exc_info.value)


def test_parse_ack_redacts_credentials_in_an_unknown_key() -> None:
    with pytest.raises(gate.GateError, match="unknown acknowledgement key") as exc_info:
        gate.parse_ack("postgresql://user:supersecret@host/db?sslmode=require=1;backup=x")
    assert "supersecret" not in str(exc_info.value)


def test_check_freshness_rounds_the_displayed_age_up_to_whole_seconds() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    with pytest.raises(gate.GateError) as exc_info:
        gate.check_freshness(ack, now=_ANCHOR + timedelta(hours=24, seconds=1, microseconds=500000))
    message = str(exc_info.value)
    assert "1 day, 0:00:02 old" in message
    assert "500000" not in message


def test_check_freshness_renders_a_sub_second_stale_age_unambiguously() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    with pytest.raises(gate.GateError) as exc_info:
        gate.check_freshness(ack, now=_ANCHOR + timedelta(hours=24, milliseconds=400))
    message = str(exc_info.value)
    assert "1 day, 0:00:01 old" in message
    assert "1 day, 0:00:00 old" not in message


def test_check_freshness_accepts_a_fresh_backup() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    _assert_freshness_accepted(ack, now=_ANCHOR + timedelta(hours=1))


def test_check_freshness_accepts_a_backup_exactly_at_the_24_hour_boundary() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    _assert_freshness_accepted(ack, now=_ANCHOR + timedelta(hours=24))


def test_check_freshness_rejects_a_backup_just_past_the_24_hour_boundary() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    with pytest.raises(gate.GateError) as exc_info:
        gate.check_freshness(ack, now=_ANCHOR + timedelta(hours=24, seconds=1))
    assert "24-hour" in str(exc_info.value)
    assert "stale" in str(exc_info.value)


def test_check_freshness_rejects_a_stale_backup_naming_timestamp_age_and_window() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    with pytest.raises(gate.GateError) as exc_info:
        gate.check_freshness(ack, now=_ANCHOR + timedelta(hours=25))
    message = str(exc_info.value)
    assert "2027-01-01T06:58:34Z" in message
    assert "1 day, 1:00:00" in message
    assert "24-hour freshness window" in message
    assert "(stale)" in message


def test_check_freshness_accepts_a_future_timestamp_within_the_clock_skew_tolerance() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    _assert_freshness_accepted(ack, now=_ANCHOR - timedelta(minutes=4))


def test_check_freshness_accepts_a_future_timestamp_exactly_at_the_clock_skew_limit() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    _assert_freshness_accepted(ack, now=_ANCHOR - timedelta(minutes=5))


def test_check_freshness_rejects_a_future_timestamp_beyond_the_clock_skew_tolerance() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    with pytest.raises(gate.GateError) as exc_info:
        gate.check_freshness(ack, now=_ANCHOR - timedelta(minutes=5, seconds=1))
    message = str(exc_info.value)
    assert "2027-01-01T06:58:34Z" in message
    assert "future" in message
    assert "5-minute clock-skew tolerance" in message


def test_check_freshness_rejects_a_naive_reference_clock() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    with pytest.raises(TypeError, match="timezone-aware"):
        gate.check_freshness(ack, now=datetime(2027, 1, 1, 6, 58, 34))


def test_check_freshness_accepts_an_aware_reference_clock_in_another_timezone() -> None:
    ack = _ack_for_timestamp(_ANCHOR)
    aware = datetime(2027, 1, 1, 8, 58, 34, tzinfo=timezone(timedelta(hours=2)))
    assert gate.check_freshness(ack, now=aware) is None


@pytest.mark.parametrize(
    ("db_revisions", "expected"),
    [
        (frozenset(), "pristine"),
        (frozenset({"head"}), "at_head"),
        (frozenset({"older"}), "pending"),
        (frozenset({"future"}), "ahead"),
    ],
    ids=["pristine", "at-head", "pending", "ahead"],
)
def test_migration_state_classifies_the_database(db_revisions: frozenset[str], expected: str) -> None:
    state = gate.migration_state(db_revisions, code_heads=frozenset({"head"}), known_revisions=frozenset({"head", "older"}))
    assert state == expected


def test_target_release_prefers_the_configured_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_VERSION", "0.4.9")
    monkeypatch.setattr(gate.alignment, "app_version", lambda: "9.9.9")
    assert gate.target_release() == "0.4.9"


def test_target_release_falls_back_to_the_image_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_VERSION", raising=False)
    monkeypatch.setattr(gate.alignment, "app_version", lambda: "0.4.9")
    assert gate.target_release() == "0.4.9"


def test_target_release_fails_closed_when_the_version_cannot_be_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_VERSION", raising=False)

    def _raise() -> str:
        raise RuntimeError("no version metadata")

    monkeypatch.setattr(gate.alignment, "app_version", _raise)
    with pytest.raises(gate.GateError, match="could not resolve"):
        gate.target_release()


def test_target_release_fails_closed_when_the_version_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_VERSION", raising=False)
    monkeypatch.setattr(gate.alignment, "app_version", lambda: "  ")
    with pytest.raises(gate.GateError, match="could not be resolved"):
        gate.target_release()


@pytest.mark.parametrize(
    ("revisions", "state"),
    [
        (frozenset(), "pristine"),
        (frozenset({"head"}), "at_head"),
        (frozenset({"future"}), "ahead"),
    ],
    ids=["pristine", "at-head", "ahead"],
)
def test_non_pending_states_need_no_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    revisions: frozenset[str],
    state: str,
) -> None:
    code = _in_process(monkeypatch, revisions=revisions)
    captured = capsys.readouterr()
    assert code == 0
    assert f"no schema-changing migration pending ({state})" in captured.out
    assert "acknowledgement not required" in captured.out


@pytest.mark.parametrize(
    ("owner", "label", "set_hint"),
    [
        ("fly-release", "Fly [release] command", "flyctl secrets set"),
        ("railway-boot", "backend boot entrypoint", "Railway service Variables"),
        ("all-in-one-boot", "all-in-one container entrypoint", "container environment"),
    ],
    ids=["fly-release", "railway-boot", "all-in-one-boot"],
)
def test_pending_migration_without_ack_is_blocked_with_actionable_guidance(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    owner: str,
    label: str,
    set_hint: str,
) -> None:
    code = _in_process(monkeypatch, revisions=frozenset({"older"}), owner=owner)
    captured = capsys.readouterr()
    assert code == 1
    assert label in captured.err
    assert gate.ACK_ENV in captured.err
    assert "pg_dump" in captured.err
    assert "DATABASE_ADMIN_URL" in captured.err
    assert "release=0.4.9;backed_up_at=" in captured.err
    assert "backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, e.g. 2027-01-01T06:58:34Z>" in captured.err
    assert "at most 24 hours old" in captured.err
    assert "Fly Managed Postgres" in captured.err
    assert "Railway Postgres" in captured.err
    assert "fly postgres backup list" in captured.err
    assert "fly postgres backup enable" in captured.err
    assert "FullBackupFrequency" not in captured.err
    assert set_hint in captured.err


def test_fly_blocked_message_prints_the_expected_secrets_command(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _in_process(monkeypatch, revisions=frozenset({"older"}), owner="fly-release")
    captured = capsys.readouterr()
    assert code == 1
    assert ("flyctl secrets set FARNA_CONTROL_UPGRADE_BACKUP_ACK='backup=<backup-reference>;release=0.4.9;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, e.g. 2027-01-01T06:58:34Z>' -a <fly-app>") in captured.err
    assert "then re-run the deploy (flyctl deploy)" in captured.err


def test_pending_migration_with_valid_ack_is_accepted_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timestamp = _fresh_timestamp()
    code = _in_process(monkeypatch, revisions=frozenset({"older"}), ack=_ack(backed_up_at=timestamp))
    captured = capsys.readouterr()
    assert code == 0
    assert "backup acknowledgement accepted" in captured.out
    assert f"backup=/backups/pre-upgrade.dump;release=0.4.9;backed_up_at={timestamp}" in captured.out


def test_accepted_ack_redacts_credentials_in_the_backup_reference(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _in_process(
        monkeypatch,
        revisions=frozenset({"older"}),
        ack=_ack(backup="postgresql://user:supersecret@host/db"),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "supersecret" not in captured.out
    assert "postgresql://***@host/db" in captured.out


@pytest.mark.parametrize(
    ("stale_ack", "fragment"),
    [
        (_ack(backed_up_at=_STALE_TIMESTAMP), "24-hour freshness window"),
        (_ack(release="0.4.8"), "names release"),
    ],
    ids=["stale-backup-timestamp", "wrong-release"],
)
def test_stale_acknowledgement_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stale_ack: str,
    fragment: str,
) -> None:
    code = _in_process(monkeypatch, revisions=frozenset({"older"}), ack=stale_ack)
    captured = capsys.readouterr()
    assert code == 1
    assert fragment in captured.err
    assert "stale" in captured.err
    assert "release=0.4.9" in captured.err


def test_pending_migration_with_a_future_backup_timestamp_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    future = _iso_utc(datetime.now(UTC) + timedelta(minutes=10))
    code = _in_process(monkeypatch, revisions=frozenset({"older"}), ack=_ack(backed_up_at=future))
    captured = capsys.readouterr()
    assert code == 1
    assert "5-minute clock-skew tolerance" in captured.err


def test_pending_migration_rejects_the_old_head_bearing_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_ack = f"backup=/backups/pre.dump;release=0.4.9;head={_head()}"
    code = _in_process(monkeypatch, revisions=frozenset({"older"}), ack=old_ack)
    captured = capsys.readouterr()
    assert code == 1
    assert "unknown acknowledgement key 'head'" in captured.err


def test_evaluation_fails_closed_without_a_database_url(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gate.alignment, "database_url_from_env", lambda: None)
    code = gate.main(["--owner", "fly-release"])
    captured = capsys.readouterr()
    assert code == 1
    assert "no DATABASE_ADMIN_URL or DATABASE_URL" in captured.err


def test_evaluation_fails_closed_when_the_image_tree_has_no_head(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gate.alignment, "database_url_from_env", lambda: "postgresql://db")
    monkeypatch.setattr(gate.alignment, "release_head", lambda: None)
    code = gate.main(["--owner", "fly-release"])
    captured = capsys.readouterr()
    assert code == 1
    assert "declares no head" in captured.err


def test_evaluation_fails_closed_and_redacts_a_database_read_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gate.alignment, "database_url_from_env", lambda: "postgresql://db")
    monkeypatch.setattr(gate.alignment, "release_head", lambda: "head")

    def _fail(_url: str) -> frozenset[str]:
        raise alignment.AlignmentCheckError("could not read postgresql://user:supersecret@host/db")

    monkeypatch.setattr(gate.alignment, "read_database_revisions", _fail)
    code = gate.main(["--owner", "fly-release"])
    captured = capsys.readouterr()
    assert code == 1
    assert "could not determine whether a migration is pending" in captured.err
    assert "supersecret" not in captured.err
    assert "postgresql://***@host/db" in captured.err


def test_pending_migration_blocks_when_the_target_release_cannot_be_resolved(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(gate.alignment, "database_url_from_env", lambda: "postgresql://db")
    monkeypatch.setattr(gate.alignment, "release_head", lambda: "head")
    monkeypatch.setattr(gate.alignment, "release_revision_ids", lambda: {"head", "older"})
    monkeypatch.setattr(gate.alignment, "read_database_revisions", lambda _url: frozenset({"older"}))

    def _raise() -> str:
        raise RuntimeError("no version metadata")

    monkeypatch.setattr(gate.alignment, "app_version", _raise)
    monkeypatch.delenv("FARNA_CONTROL_VERSION", raising=False)
    monkeypatch.delenv(gate.ACK_ENV, raising=False)
    code = gate.main(["--owner", "fly-release"])
    captured = capsys.readouterr()
    assert code == 1
    assert "could not resolve the target release version" in captured.err


def test_module_entrypoint_runs_main_and_exits_with_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gate.alignment, "database_url_from_env", lambda: None)
    monkeypatch.setattr(sys, "argv", ["backup_gate", "--owner", "fly-release"])
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(str(gate.__file__), run_name="__main__")
    assert exc_info.value.code == 1


@pytest.mark.posix_only
def test_pending_migration_without_ack_is_blocked(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result = _run_gate(tmp_path, database_url=url)
    assert result.returncode == 1
    assert gate.ACK_ENV in result.stderr
    assert "release=0.4.9;backed_up_at=" in result.stderr


@pytest.mark.posix_only
def test_pending_migration_with_valid_ack_is_accepted(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result = _run_gate(tmp_path, database_url=url, ack=_ack())
    assert result.returncode == 0
    assert "backup acknowledgement accepted" in result.stdout


@pytest.mark.posix_only
def test_pending_migration_with_stale_ack_is_rejected(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result = _run_gate(tmp_path, database_url=url, ack=_ack(backed_up_at=_STALE_TIMESTAMP))
    assert result.returncode == 1
    assert "stale" in result.stderr


@pytest.mark.posix_only
def test_at_head_database_needs_no_ack(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_head()})
    result = _run_gate(tmp_path, database_url=url)
    assert result.returncode == 0
    assert "acknowledgement not required" in result.stdout


@pytest.mark.posix_only
def test_pristine_database_needs_no_ack(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, set(), create_table=False)
    result = _run_gate(tmp_path, database_url=url)
    assert result.returncode == 0
    assert "acknowledgement not required" in result.stdout


@pytest.mark.posix_only
def test_ahead_database_is_not_a_pending_migration(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {"future_revision"})
    result = _run_gate(tmp_path, database_url=url)
    assert result.returncode == 0
    assert "acknowledgement not required" in result.stdout


def _write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _forwarding_stub(python_name: str, *, real_python: str) -> str:
    return f"""#!/bin/sh
printf '%s %s\\n' "{python_name}" "$*" >> "${{STUB_LOG:?}}"
case "$*" in
  *farna.launcher.backup_gate*) exec "{real_python}" "$@" ;;
  *farna.db.alignment*--report*) printf '%s\\n' "${{STUB_ALIGN:-}}"; exit 0 ;;
esac
exit 0
"""


_LOG_STUB = '#!/bin/sh\nprintf \'%s %s\\n\' "{name}" "$*" >> "${{STUB_LOG:?}}"\nexit 0\n'


def _run_fly_release(
    tmp_path: Path,
    *,
    database_url: str,
    align_state: str = "ok",
    ack: str | None = None,
    rehearsal: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    app_root = tmp_path / "app"
    (app_root / "deploy" / "fly").mkdir(parents=True)
    (app_root / "deploy" / "fly" / "bootstrap_db.py").write_text("pass\n", encoding="utf-8")
    release_tmp = tmp_path / "tmp"
    release_tmp.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    _write_stub(stub_bin, "python3", _forwarding_stub("python3", real_python=sys.executable))
    _write_stub(stub_bin, "alembic", _LOG_STUB.format(name="alembic"))
    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "STUB_ALIGN": align_state,
        "HOME": str(tmp_path / "home"),
        "FARNA_CONTROL_APP_ROOT": str(app_root),
        "FARNA_CONTROL_RELEASE_TMP": str(release_tmp),
        "FARNA_CONTROL_VERSION": "0.4.9",
        "DATABASE_URL": database_url,
        "PYTHONPATH": str(_SRC),
    }
    if ack is not None:
        env[gate.ACK_ENV] = ack
    if rehearsal:
        env["ALEMBIC_REHEARSAL"] = "1"
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped release script under test
        ["/bin/bash", str(_FLY_RELEASE)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return result, calls


@pytest.mark.posix_only
def test_fly_release_pending_without_ack_fails_before_migrating(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_fly_release(tmp_path, database_url=url)
    assert result.returncode != 0
    assert "FARNA_CONTROL_UPGRADE_BACKUP_ACK" in result.stderr
    assert "pg_dump" in result.stderr
    assert not [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_fly_release_rehearsal_skips_backup_gate_when_migration_pending(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_fly_release(tmp_path, database_url=url, rehearsal=True)
    assert result.returncode == 0, result.stderr
    assert "skipping the migration backup acknowledgement gate" in result.stdout
    assert "farna.launcher.backup_gate" not in "\n".join(calls)
    assert [call for call in calls if call.startswith("alembic upgrade heads")]


@pytest.mark.posix_only
def test_fly_release_pending_with_valid_ack_migrates(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_fly_release(tmp_path, database_url=url, ack=_ack())
    assert result.returncode == 0, result.stderr
    assert "backup acknowledgement accepted" in result.stdout
    assert [call for call in calls if call.startswith("alembic upgrade heads")]


@pytest.mark.posix_only
def test_fly_release_pending_with_stale_ack_is_rejected(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_fly_release(tmp_path, database_url=url, ack=_ack(backed_up_at=_STALE_TIMESTAMP))
    assert result.returncode != 0
    assert "stale" in result.stderr
    assert "24-hour" in result.stderr
    assert not [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_fly_release_at_head_needs_no_ack(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_head()})
    result, calls = _run_fly_release(tmp_path, database_url=url)
    assert result.returncode == 0, result.stderr
    assert "acknowledgement not required" in result.stdout
    assert [call for call in calls if call.startswith("alembic upgrade heads")]


@pytest.mark.posix_only
def test_fly_release_ahead_database_skips_without_gate(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_fly_release(tmp_path, database_url=url, align_state="ahead")
    assert result.returncode == 0, result.stderr
    assert "SKIP MIGRATION" in result.stderr
    assert "farna.launcher.backup_gate" not in "\n".join(calls)
    assert not [call for call in calls if call.startswith("alembic upgrade")]


def _run_boot_entrypoint(
    tmp_path: Path,
    *,
    entrypoint: Path = _BACKEND_ENTRYPOINT,
    database_url: str,
    align_state: str = "ok",
    ack: str | None = None,
    snapshot_dir: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    log_path = tmp_path / "calls.log"
    _write_stub(stub_bin, "python", _forwarding_stub("python", real_python=sys.executable))
    for name in ("alembic", "uvicorn", "supervisord"):
        _write_stub(stub_bin, name, _LOG_STUB.format(name=name))
    env = {
        "PATH": os.pathsep.join((str(stub_bin), "/usr/bin", "/bin")),
        "STUB_LOG": str(log_path),
        "STUB_ALIGN": align_state,
        "HOME": str(tmp_path / "home"),
        "FARNA_CONTROL_VERSION": "0.4.9",
        "DATABASE_URL": database_url,
        "DATABASE_ADMIN_URL": database_url,
        "PYTHONPATH": str(_SRC),
    }
    if ack is not None:
        env[gate.ACK_ENV] = ack
    if snapshot_dir is not None:
        env["FARNA_CONTROL_SNAPSHOT_DIR"] = snapshot_dir
    result = subprocess.run(  # noqa: S603 - fixed argv, the shipped entrypoint under test
        ["/bin/sh", str(entrypoint)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    return result, calls


@pytest.mark.posix_only
def test_railway_boot_pending_without_ack_fails_before_migrating(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url)
    assert result.returncode != 0
    assert "FARNA_CONTROL_UPGRADE_BACKUP_ACK" in result.stderr
    assert "pg_dump" in result.stderr
    assert "Railway service Variables" in result.stderr
    assert not [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_railway_boot_pending_with_valid_ack_migrates(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url, ack=_ack())
    assert result.returncode == 0, result.stderr
    assert "backup acknowledgement accepted" in result.stdout
    assert [call for call in calls if call.startswith("alembic upgrade heads")]
    assert [call for call in calls if call.startswith("uvicorn ")]


@pytest.mark.posix_only
def test_railway_boot_pending_with_stale_ack_is_rejected(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url, ack=_ack(backed_up_at=_STALE_TIMESTAMP))
    assert result.returncode != 0
    assert "stale" in result.stderr
    assert "24-hour" in result.stderr
    assert not [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_railway_boot_pending_with_wrong_release_ack_is_rejected(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url, ack=_ack(release="0.4.8"))
    assert result.returncode != 0
    assert "stale" in result.stderr
    assert "names release" in result.stderr
    assert not [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_railway_boot_at_head_needs_no_ack(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_head()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url)
    assert result.returncode == 0, result.stderr
    assert "acknowledgement not required" in result.stdout
    assert [call for call in calls if call.startswith("alembic upgrade heads")]


@pytest.mark.posix_only
def test_railway_boot_ahead_database_skips_without_gate(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url, align_state="ahead")
    assert result.returncode == 0, result.stderr
    assert "SKIP MIGRATION" in result.stderr
    assert "farna.launcher.backup_gate" not in "\n".join(calls)
    assert not [call for call in calls if call.startswith("alembic upgrade")]


@pytest.mark.posix_only
def test_a_configured_snapshot_directory_takes_the_snapshot_instead_of_requiring_ack(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, database_url=url, snapshot_dir=str(tmp_path / "backups"))
    assert result.returncode == 0, result.stderr
    assert [call for call in calls if "farna.launcher.upgrade" in call]
    assert [call for call in calls if call.startswith("alembic upgrade heads")]
    assert "farna.launcher.backup_gate" not in "\n".join(calls)
    assert gate.ACK_ENV not in result.stderr


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("database_url_revision", "ack", "expected_rc"),
    [
        ("older", None, 1),
        ("older", "valid", 0),
        ("head", None, 0),
    ],
    ids=["pending-no-ack", "pending-valid-ack", "at-head"],
)
def test_all_in_one_supervisor_entrypoint_applies_the_gate(
    tmp_path: Path,
    database_url_revision: str,
    ack: str | None,
    expected_rc: int,
) -> None:
    revisions = {_older_revision()} if database_url_revision == "older" else {_head()}
    url = _write_sqlite(tmp_path, revisions)
    resolved_ack = _ack() if ack == "valid" else ack
    result, calls = _run_boot_entrypoint(tmp_path, entrypoint=_SUPERVISOR_ENTRYPOINT, database_url=url, ack=resolved_ack)
    assert result.returncode == expected_rc, result.stderr
    alembic_calls = [call for call in calls if call.startswith("alembic upgrade")]
    if expected_rc == 0:
        assert alembic_calls
        assert any(call.startswith("supervisord ") for call in calls)
    else:
        assert not alembic_calls
        assert not any(call.startswith("supervisord ") for call in calls)
        assert "FARNA_CONTROL_UPGRADE_BACKUP_ACK" in result.stderr


@pytest.mark.posix_only
def test_all_in_one_supervisor_snapshot_directory_bypasses_the_gate(tmp_path: Path) -> None:
    url = _write_sqlite(tmp_path, {_older_revision()})
    result, calls = _run_boot_entrypoint(tmp_path, entrypoint=_SUPERVISOR_ENTRYPOINT, database_url=url, snapshot_dir=str(tmp_path / "backups"))
    assert result.returncode == 0, result.stderr
    assert [call for call in calls if "farna.launcher.upgrade" in call]
    assert [call for call in calls if call.startswith("alembic upgrade heads")]
    assert "farna.launcher.backup_gate" not in "\n".join(calls)


def test_dev_compose_sets_a_snapshot_directory_so_the_gate_does_not_apply() -> None:
    import yaml

    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["backend"]["environment"]
    assert environment["FARNA_CONTROL_SNAPSHOT_DIR"] == "/tmp/farna-pre-upgrade-snapshots"
