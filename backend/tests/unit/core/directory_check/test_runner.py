"""The check run: what it records, and that a failure never looks like success (FAR-3735)."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.exc import IntegrityError

from farna.auth.secret_storage import encrypt_stored_secret
from farna.core import saq_worker
from farna.core.directory_check import runner
from farna.core.directory_check.compare import Comparison
from farna.db.crud import directory_check as crud
from farna.db.models.directory_check import DirectoryCheckRun, DirectoryConnection, DirectoryGroupLink
from tests.unit.core.directory_check.conftest import ADMIN_ID, ORG_ID, TEAM_ID, Database
from tests.unit.core.directory_check.fakes import (
    GROUP_ID,
    OKTA_DOMAIN,
    TENANT_ID,
    Recorder,
    entra_handler,
    entra_user,
    okta_handler,
    okta_user,
    private_key_pem,
)
from tests.unit.scim.helpers import make_settings

FERNET_KEY = Fernet.generate_key().decode()


def _connection(provider: str = "okta", credential: str | None = None, key: str = FERNET_KEY) -> DirectoryConnection:
    okta = provider == "okta"
    return DirectoryConnection(
        organisation_id=ORG_ID,
        provider=provider,
        domain=OKTA_DOMAIN if okta else None,
        tenant_id=None if okta else TENANT_ID,
        client_id="client",
        credential_ciphertext=encrypt_stored_secret(credential or private_key_pem(), key),
        match_attribute="id",
    )


def _link() -> DirectoryGroupLink:
    return DirectoryGroupLink(organisation_id=ORG_ID, team_id=TEAM_ID, group_id=GROUP_ID)


def _start(database: Database) -> uuid.UUID:
    run = database.run(lambda session: crud.create_run(session, ORG_ID, ADMIN_ID))
    return run.id


def _execute(database: Database, run_id: uuid.UUID, recorder: Recorder) -> tuple[str, DirectoryCheckRun]:
    outcome = asyncio.run(runner.execute_check(database.maker, run_id, ORG_ID, fernet_key=FERNET_KEY, client_factory=recorder.client))
    (row,) = database.all(DirectoryCheckRun)
    return outcome, row


def test_a_successful_check_stores_findings_and_changes_nothing(database: Database) -> None:
    database.add(_connection(), _link())
    recorder = Recorder(okta_handler(users=[okta_user("u-member", "member@x.io"), okta_user("u-admin", "admin@x.io")], members=[okta_user("u-admin", "admin@x.io")]))

    outcome, row = _execute(database, _start(database), recorder)

    assert (outcome, row.status, row.error_code, row.truncated) == ("succeeded", "succeeded", None, False)
    assert [f["type"] for f in row.findings_json] == ["scim_missing_from_group", "group_member_not_in_team"]
    assert row.counts_json["total"] == 2
    assert row.finished_at is not None
    assert all(request.method == "GET" for request in recorder.requests[1:])


def test_an_entra_connection_reads_graph(database: Database) -> None:
    database.add(_connection("entra", "s3cret"), _link())
    recorder = Recorder(entra_handler(users=[entra_user("u-member", "member@x.io")], members=[entra_user("u-member", "member@x.io")]))

    outcome, row = _execute(database, _start(database), recorder)

    assert (outcome, row.counts_json["total"]) == ("succeeded", 0)


@pytest.mark.parametrize("status_code", [401, 403, 500])
def test_a_provider_failure_records_a_failed_run_with_no_findings(database: Database, status_code: int) -> None:
    database.add(_connection(), _link())

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/groups"):
            return httpx.Response(status_code, json={"errorSummary": "provider body"})
        return okta_handler(users=[okta_user("u-member", "member@x.io")], members=[])(request)

    outcome, row = _execute(database, _start(database), Recorder(handle))

    assert (outcome, row.status) == ("failed", "failed")
    assert row.error_code in {"auth_failed", "forbidden", "provider_error"}
    assert (row.findings_json, row.counts_json) == ([], {})


@pytest.mark.parametrize(
    ("rows", "code"),
    [
        ([], "not_configured"),
        (["connection"], "no_group_links"),
        (["wrong_key", "link"], "credential_unreadable"),
    ],
)
def test_a_check_that_cannot_start_fails_with_its_reason(database: Database, rows: list[str], code: str) -> None:
    builders: dict[str, Any] = {"connection": _connection, "link": _link, "wrong_key": lambda: _connection(key=Fernet.generate_key().decode())}
    database.add(*(builders[name]() for name in rows))

    outcome, row = _execute(database, _start(database), Recorder(okta_handler(users=[], members=[])))

    assert (outcome, row.status, row.error_code) == ("failed", "failed", code)


def test_an_unexpected_error_is_recorded_without_its_text(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    database.add(_connection(), _link())

    with (
        patch.object(runner, "compare", side_effect=RuntimeError("secret detail")),
        caplog.at_level(logging.ERROR, logger="farna.core.directory_check.runner"),
    ):
        outcome, row = _execute(database, _start(database), Recorder(okta_handler(users=[], members=[])))

    assert (outcome, row.error_code) == ("failed", "internal_error")
    assert "secret detail" not in caplog.text
    records = [record for record in caplog.records if record.name == "farna.core.directory_check.runner"]
    assert any(record.getMessage() == "directory_check.internal_error" for record in records)
    assert any(getattr(record, "error_type", None) == "RuntimeError" for record in records)


def test_a_read_past_the_deadline_is_a_timeout(database: Database) -> None:
    database.add(_connection(), _link())

    async def never(self: object, group_ids: object) -> None:
        await asyncio.sleep(30)

    with patch.object(runner.OktaDirectory, "fetch", new=never), patch.object(runner, "READ_DEADLINE_SECONDS", 0.01):
        outcome, row = _execute(database, _start(database), Recorder(okta_handler(users=[], members=[])))

    assert (outcome, row.error_code) == ("failed", "timeout")


def test_a_run_already_marked_stale_is_not_run_or_overwritten(database: Database) -> None:
    database.add(_connection(), _link())
    run_id = _start(database)
    database.run(lambda session: crud.fail_run(session, ORG_ID, run_id, "stale"))
    recorder = Recorder(okta_handler(users=[], members=[]))

    outcome, row = _execute(database, run_id, recorder)

    assert (outcome, row.status, row.error_code) == ("skipped", "failed", "stale")
    assert not recorder.requests


def test_succeed_run_reports_true_when_it_finishes_a_running_run(database: Database) -> None:
    run_id = _start(database)

    updated = database.run(lambda session: crud.succeed_run(session, ORG_ID, run_id, counts={}, findings=[], truncated=False))

    assert updated is True
    (row,) = database.all(DirectoryCheckRun)
    assert row.status == "succeeded"


def test_succeed_run_reports_false_when_the_run_already_finished(database: Database) -> None:
    run_id = _start(database)
    database.run(lambda session: crud.fail_run(session, ORG_ID, run_id, "stale"))

    updated = database.run(lambda session: crud.succeed_run(session, ORG_ID, run_id, counts={}, findings=[], truncated=False))

    assert updated is False
    (row,) = database.all(DirectoryCheckRun)
    assert row.status == "failed"
    assert row.error_code == "stale"
    assert not row.findings_json


def test_a_run_finished_during_the_read_is_not_overwritten(database: Database) -> None:
    database.add(_connection(), _link())
    run_id = _start(database)

    async def mark_failed_during_read(_inputs: object) -> Comparison:
        async with database.maker() as session, session.begin():
            await crud.fail_run(session, ORG_ID, run_id, "stale")
        return Comparison(findings=[], counts={}, truncated=False)

    with patch.object(runner, "_read_and_compare", new=mark_failed_during_read):
        outcome, row = _execute(database, run_id, Recorder(okta_handler(users=[], members=[])))

    assert outcome == "skipped"
    assert row.status == "failed"
    assert row.error_code == "stale"
    assert not row.findings_json
    assert not row.counts_json


def test_only_one_check_runs_at_a_time(database: Database) -> None:
    _start(database)

    with pytest.raises(IntegrityError, match="UNIQUE"):
        _start(database)


def test_the_cleanup_job_fails_stale_runs_and_purges_old_ones(database: Database) -> None:
    now = datetime.now(UTC)
    database.add(
        DirectoryCheckRun(organisation_id=ORG_ID, status="running", started_at=now - timedelta(hours=1), counts_json={}, findings_json=[]),
        DirectoryCheckRun(organisation_id=ORG_ID, status="succeeded", started_at=now - timedelta(days=91), counts_json={}, findings_json=[]),
    )

    with patch.object(saq_worker, "_cleanup_session_factory", return_value=database.maker):
        result = asyncio.run(saq_worker.directory_check_cleanup({}))

    (row,) = database.all(DirectoryCheckRun)
    assert (result, row.status, row.error_code) == ({"status": "ok"}, "failed", "stale")


def test_the_job_runs_the_check_with_the_configured_key() -> None:
    run_id = uuid.uuid4()
    configured_key = "configured-fernet-key-0123456789ab"
    check = AsyncMock(return_value="succeeded")

    with (
        patch.object(runner, "execute_check", new=check),
        patch.object(saq_worker, "_make_session_factory", return_value="factory"),
        patch.object(saq_worker, "get_settings", return_value=make_settings(fernet_key=configured_key)),
    ):
        result = asyncio.run(saq_worker.execute_directory_check({}, run_id=str(run_id), org_id=str(ORG_ID)))

    assert result == {"status": "succeeded"}
    assert check.await_args is not None
    assert check.await_args.args == ("factory", run_id, ORG_ID)
    assert check.await_args.kwargs["fernet_key"] == configured_key


def test_the_job_is_registered_under_the_name_that_is_enqueued() -> None:
    names = [name for name, _ in saq_worker._runs_functions()]

    assert runner.JOB_FUNCTION in names


async def test_enqueue_puts_a_single_attempt_job_on_the_runs_queue() -> None:
    queue = AsyncMock()
    run_id = uuid.uuid4()

    with patch("saq.queue.redis.RedisQueue", return_value=queue), patch.object(runner.aioredis, "from_url", return_value=AsyncMock()):
        await runner.enqueue_check(run_id, ORG_ID)

    assert queue.enqueue.await_args is not None
    assert queue.enqueue.await_args.args == (runner.JOB_FUNCTION,)
    kwargs = queue.enqueue.await_args.kwargs
    assert (kwargs["run_id"], kwargs["org_id"], kwargs["retries"]) == (str(run_id), str(ORG_ID), 1)
