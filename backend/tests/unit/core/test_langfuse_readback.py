"""Unit tests for Langfuse read-back verification of trace refs (FAR-3803)."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from farna.core import langfuse_readback as readback_module
from farna.core.langfuse_readback import (
    CONFIRMED_RECHECK_INTERVAL_SECONDS,
    GRACE_WINDOW_SECONDS,
    OBSERVATIONS_FIELDS,
    READBACK_LOOKBACK_SECONDS,
    RECHECK_INTERVAL_SECONDS,
    SETTLED_RECHECK_STATUSES,
    UNVERIFIED_STATUSES,
    LangfuseReadCredentials,
    ReadbackOutcome,
    _observation_matches,
    _readback_refs_from_config,
    apply_readback_outcome,
    fetch_trace_observations,
    resolve_org_read_credentials,
    verify_trace_refs_sweep,
)
from farna.core.secrets_backend import CredentialReferenceError
from farna.db.models.run_trace_ref import (
    TRACE_STATUS_ABSENT,
    TRACE_STATUS_CONFIGURED,
    TRACE_STATUS_CONFIRMED,
    TRACE_STATUS_PENDING,
    TRACE_STATUS_SESSION_SEEN,
    TRACE_STATUS_STALE,
    TRACE_STATUS_UNVERIFIABLE,
)

_ORG = uuid.UUID("00000000-0000-0000-0000-000000000a01")
_ORG_B = uuid.UUID("00000000-0000-0000-0000-000000000a02")
_RUN = uuid.UUID("00000000-0000-0000-0000-000000000b01")
_NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
_OLD = _NOW - timedelta(seconds=GRACE_WINDOW_SECONDS + 60)
_RECENT = _NOW - timedelta(seconds=30)
_HOST = "https://langfuse.example.com"
_PROJECT_ID = "proj-trace-readback"
_SESSION = "ses_trace_readback"
_RUN_TAG = f"farna:run_id={_RUN}"
_NODE_TAG = "farna:node_id=node-a"
_ATTEMPT_TAG = "farna:attempt=1"
_MATCHING_TAGS = [_RUN_TAG, _NODE_TAG, _ATTEMPT_TAG]


class _Result:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = list(rows or [])

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def __iter__(self) -> Any:
        return iter(self._rows)


class _Begin:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, results: list[Any] | None = None) -> None:
        self._results = list(results or [])
        self.statements: list[Any] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    def begin(self) -> _Begin:
        return _Begin()

    async def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> Any:
        self.statements.append(statement)
        if self._results:
            result = self._results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return _Result()


def _ref(
    ref_id: uuid.UUID,
    *,
    status: str,
    created_at: datetime | None = None,
    confirmed_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=ref_id,
        run_tag=_RUN_TAG,
        node_tag=_NODE_TAG,
        attempt_tag=_ATTEMPT_TAG,
        session_id=_SESSION,
        status=status,
        confirmed_at=confirmed_at,
        created_at=created_at if created_at is not None else _OLD,
    )


def _patch_background_sessions(monkeypatch: pytest.MonkeyPatch, sessions: list[_FakeSession]) -> list[uuid.UUID]:
    seen_orgs: list[uuid.UUID] = []

    @asynccontextmanager
    async def _background(org_id: uuid.UUID, *, session_factory: Any = None) -> Any:
        seen_orgs.append(org_id)
        yield sessions.pop(0)

    monkeypatch.setattr(readback_module, "background_session", _background)
    return seen_orgs


class TestReadbackStateTransitions:
    def test_match_confirms_an_unverified_status_with_timestamp(self) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_SESSION_SEEN,
            confirmed_at=None,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_CONFIRMED
        assert confirmed_at == _NOW

    @pytest.mark.parametrize(
        "current_status",
        [TRACE_STATUS_CONFIGURED, TRACE_STATUS_SESSION_SEEN, TRACE_STATUS_PENDING],
    )
    def test_match_upgrades_every_unverified_status(self, current_status: str) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=current_status,
            confirmed_at=None,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_CONFIRMED
        assert confirmed_at == _NOW

    def test_match_on_confirmed_preserves_first_confirmation_timestamp(self) -> None:
        first_confirmed = _NOW - timedelta(hours=2)
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_CONFIRMED,
            confirmed_at=first_confirmed,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_CONFIRMED
        assert confirmed_at == first_confirmed

    def test_match_on_confirmed_without_timestamp_sets_one(self) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_CONFIRMED,
            confirmed_at=None,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_CONFIRMED
        assert confirmed_at == _NOW

    def test_match_reconfirms_stale_with_new_timestamp(self) -> None:
        old_confirmed = _NOW - timedelta(hours=2)
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_STALE,
            confirmed_at=old_confirmed,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_CONFIRMED
        assert confirmed_at == _NOW

    @pytest.mark.parametrize(
        "current_status",
        [TRACE_STATUS_CONFIGURED, TRACE_STATUS_SESSION_SEEN, TRACE_STATUS_PENDING],
    )
    def test_transient_error_moves_unverified_ref_to_pending(self, current_status: str) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=current_status,
            confirmed_at=None,
            outcome=ReadbackOutcome.TRANSIENT_ERROR,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_PENDING
        assert confirmed_at is None

    @pytest.mark.parametrize(
        "current_status",
        [TRACE_STATUS_CONFIRMED, TRACE_STATUS_STALE, TRACE_STATUS_ABSENT],
    )
    def test_transient_error_never_downgrades_a_settled_ref(self, current_status: str) -> None:
        existing_confirmed = _NOW - timedelta(hours=1)
        status, confirmed_at = apply_readback_outcome(
            current_status=current_status,
            confirmed_at=existing_confirmed,
            outcome=ReadbackOutcome.TRANSIENT_ERROR,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == current_status
        assert confirmed_at == existing_confirmed

    def test_no_match_within_grace_keeps_ref_pending(self) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_SESSION_SEEN,
            confirmed_at=None,
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=_RECENT,
            now=_NOW,
        )

        assert status == TRACE_STATUS_PENDING
        assert confirmed_at is None

    def test_no_match_at_exact_grace_boundary_is_absent(self) -> None:
        created = _NOW - timedelta(seconds=GRACE_WINDOW_SECONDS)
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_CONFIGURED,
            confirmed_at=None,
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=created,
            now=_NOW,
        )

        assert status == TRACE_STATUS_ABSENT
        assert confirmed_at is None

    def test_no_match_past_grace_marks_absent(self) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_PENDING,
            confirmed_at=None,
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_ABSENT
        assert confirmed_at is None

    def test_no_match_on_confirmed_marks_stale_and_keeps_timestamp(self) -> None:
        existing_confirmed = _NOW - timedelta(hours=1)
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_CONFIRMED,
            confirmed_at=existing_confirmed,
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_STALE
        assert confirmed_at == existing_confirmed

    def test_no_match_on_stale_and_absent_is_stable(self) -> None:
        stale_status, stale_confirmed = apply_readback_outcome(
            current_status=TRACE_STATUS_STALE,
            confirmed_at=_NOW - timedelta(hours=1),
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )
        absent_status, absent_confirmed = apply_readback_outcome(
            current_status=TRACE_STATUS_ABSENT,
            confirmed_at=None,
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert stale_status == TRACE_STATUS_STALE
        assert stale_confirmed == _NOW - timedelta(hours=1)
        assert absent_status == TRACE_STATUS_ABSENT
        assert absent_confirmed is None

    @pytest.mark.parametrize(
        "outcome",
        [ReadbackOutcome.MATCH, ReadbackOutcome.NO_MATCH, ReadbackOutcome.TRANSIENT_ERROR],
    )
    def test_unverifiable_status_is_never_rewritten(self, outcome: ReadbackOutcome) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_UNVERIFIABLE,
            confirmed_at=None,
            outcome=outcome,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == TRACE_STATUS_UNVERIFIABLE
        assert confirmed_at is None

    def test_unknown_status_is_left_untouched(self) -> None:
        status, confirmed_at = apply_readback_outcome(
            current_status="mystery",
            confirmed_at=None,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=_OLD,
            now=_NOW,
        )

        assert status == "mystery"
        assert confirmed_at is None

    def test_naive_timestamps_are_treated_as_utc(self) -> None:
        naive_now = _NOW.replace(tzinfo=None)
        naive_created = _RECENT.replace(tzinfo=None)

        status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_SESSION_SEEN,
            confirmed_at=None,
            outcome=ReadbackOutcome.NO_MATCH,
            ref_created_at=naive_created,
            now=naive_now,
        )

        assert status == TRACE_STATUS_PENDING
        assert confirmed_at is None
        confirmed_status, confirmed_at = apply_readback_outcome(
            current_status=TRACE_STATUS_SESSION_SEEN,
            confirmed_at=None,
            outcome=ReadbackOutcome.MATCH,
            ref_created_at=naive_created,
            now=naive_now,
        )
        assert confirmed_status == TRACE_STATUS_CONFIRMED
        assert confirmed_at == _NOW


class TestObservationMatching:
    def test_session_match_requires_equal_session_and_all_exact_tags(self) -> None:
        items = [{"sessionId": _SESSION, "traceId": "t-1", "tags": _MATCHING_TAGS}]
        tags = {"run_tag": _RUN_TAG, "node_tag": _NODE_TAG, "attempt_tag": _ATTEMPT_TAG}

        assert _observation_matches(items, session_id=_SESSION, **tags) is True
        assert _observation_matches(items, session_id="ses_other", **tags) is False

    def test_matching_session_without_exact_tags_is_not_a_match(self) -> None:
        tags = {"run_tag": _RUN_TAG, "node_tag": _NODE_TAG, "attempt_tag": _ATTEMPT_TAG}
        assert _observation_matches([{"sessionId": _SESSION, "traceId": "t-1"}], session_id=_SESSION, **tags) is False
        assert _observation_matches([{"sessionId": _SESSION, "traceId": "t-1", "tags": None}], session_id=_SESSION, **tags) is False

    def test_matching_session_with_wrong_node_or_attempt_tag_is_not_a_match(self) -> None:
        tags = {"run_tag": _RUN_TAG, "node_tag": _NODE_TAG, "attempt_tag": _ATTEMPT_TAG}
        wrong_node = [{"sessionId": _SESSION, "tags": [_RUN_TAG, "farna:node_id=node-b", _ATTEMPT_TAG]}]
        wrong_attempt = [{"sessionId": _SESSION, "tags": [_RUN_TAG, _NODE_TAG, "farna:attempt=2"]}]

        assert _observation_matches(wrong_node, session_id=_SESSION, **tags) is False
        assert _observation_matches(wrong_attempt, session_id=_SESSION, **tags) is False

    def test_empty_items_never_match(self) -> None:
        assert _observation_matches([], session_id=_SESSION, run_tag=_RUN_TAG, node_tag=_NODE_TAG, attempt_tag=_ATTEMPT_TAG) is False

    def test_tag_match_without_session_requires_every_exact_tag(self) -> None:
        tags = {"run_tag": _RUN_TAG, "node_tag": _NODE_TAG, "attempt_tag": _ATTEMPT_TAG}

        assert _observation_matches([{"tags": _MATCHING_TAGS}], session_id=None, **tags) is True
        assert _observation_matches([{"traceId": "t-1"}], session_id=None, **tags) is False
        assert _observation_matches([{"tags": None}], session_id=None, **tags) is False
        assert _observation_matches([{"tags": [_RUN_TAG]}], session_id=None, **tags) is False
        assert _observation_matches([{"tags": [_RUN_TAG, _NODE_TAG]}], session_id=None, **tags) is False

    def test_tag_match_rejects_observation_with_unrelated_tags(self) -> None:
        items = [{"tags": ["farna:run_id=other"]}]

        assert _observation_matches(items, session_id=None, run_tag=_RUN_TAG, node_tag=_NODE_TAG, attempt_tag=_ATTEMPT_TAG) is False


def _mock_client(handler: Any) -> Any:
    clients: list[httpx.AsyncClient] = []

    async def _factory(url: str) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        return client

    return _factory, clients


async def _fetch(handler: Any, **overrides: Any) -> tuple[ReadbackOutcome, list[httpx.AsyncClient], list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def _recording(request: httpx.Request) -> Any:
        requests.append(request)
        return handler(request)

    factory, clients = _mock_client(_recording)
    kwargs: dict[str, Any] = {
        "host": _HOST,
        "run_tag": _RUN_TAG,
        "node_tag": _NODE_TAG,
        "attempt_tag": _ATTEMPT_TAG,
        "session_id": _SESSION,
        "public_key": "pk-lf-test",
        "secret_key": "sk-lf-secret-value",
        "from_start_time": _NOW - timedelta(hours=1),
        "client_factory": factory,
    }
    kwargs.update(overrides)
    outcome = await fetch_trace_observations(**kwargs)
    return outcome, clients, requests


class TestFetchTraceObservations:
    async def test_match_returns_match_and_sends_expected_filters_and_basic_auth(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"sessionId": _SESSION, "traceId": "trace-1", "tags": _MATCHING_TAGS}]})

        outcome, clients, requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.MATCH
        assert clients[0].is_closed is True
        request = requests[0]
        assert request.url.path == "/api/public/v2/observations"
        assert request.url.params["fields"] == OBSERVATIONS_FIELDS
        assert request.url.params["sessionId"] == _SESSION
        assert request.url.params["fromStartTime"].endswith("Z")
        assert "tags" not in request.url.params
        assert "filter" not in request.url.params
        expected_token = base64.b64encode(b"pk-lf-test:sk-lf-secret-value").decode()
        assert request.headers["authorization"] == f"Basic {expected_token}"

    async def test_session_match_with_wrong_node_tag_is_no_match(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            tags = [_RUN_TAG, "farna:node_id=node-b", _ATTEMPT_TAG]
            return httpx.Response(200, json={"data": [{"sessionId": _SESSION, "tags": tags}]})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.NO_MATCH

    async def test_no_match_returns_no_match(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": []})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.NO_MATCH

    async def test_wrong_session_returns_no_match(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"sessionId": "ses_other", "traceId": "trace-1", "tags": _MATCHING_TAGS}]})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.NO_MATCH

    async def test_empty_page_with_cursor_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [], "meta": {"cursor": "cGluZw=="}})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_unmatched_page_with_cursor_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"sessionId": "ses_other"}], "meta": {"cursor": "cGluZw=="}})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_empty_page_with_blank_cursor_is_no_match(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [], "meta": {"cursor": ""}})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.NO_MATCH

    async def test_unknown_session_filters_by_run_tag_and_matches_exact_tags(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"traceId": "trace-1", "tags": ["farna:other", *_MATCHING_TAGS]}]})

        outcome, _clients, requests = await _fetch(handler, session_id=None)

        assert outcome is ReadbackOutcome.MATCH
        request = requests[0]
        assert "sessionId" not in request.url.params
        assert request.url.params["fields"] == OBSERVATIONS_FIELDS
        assert json.loads(request.url.params["filter"]) == [{"type": "arrayOptions", "column": "tags", "operator": "any of", "value": [_RUN_TAG]}]

    async def test_unknown_session_run_tag_only_observation_is_no_match(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"traceId": "trace-1", "tags": [_RUN_TAG]}]})

        outcome, _clients, _requests = await _fetch(handler, session_id=None)

        assert outcome is ReadbackOutcome.NO_MATCH

    async def test_unknown_session_untagged_observation_is_no_match(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"traceId": "trace-1"}]})

        outcome, _clients, _requests = await _fetch(handler, session_id=None)

        assert outcome is ReadbackOutcome.NO_MATCH

    @pytest.mark.parametrize(
        ("status_code", "failure_kind"),
        [(401, "auth"), (403, "auth"), (404, "contract"), (422, "contract"), (500, "network"), (503, "network")],
    )
    async def test_non_2xx_status_is_transient_with_typed_failure_kind(
        self,
        status_code: int,
        failure_kind: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json={"error": "nope"})

        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")
        outcome, clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR
        assert clients[0].is_closed is True
        assert caplog.records[-1].failure_kind == failure_kind
        assert caplog.records[-1].status_code == status_code

    async def test_timeout_is_transient_with_network_failure_kind(self, caplog: pytest.LogCaptureFixture) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")
        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR
        assert caplog.records[-1].failure_kind == "network"

    async def test_malformed_payload_is_contract_failure_kind(self, caplog: pytest.LogCaptureFixture) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": "not-a-list"})

        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")
        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR
        assert caplog.records[-1].failure_kind == "contract"

    async def test_unexpected_transport_exception_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise RuntimeError("socket exploded")

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_stream_cancellation_propagates(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await _fetch(handler)

    async def test_client_close_failure_is_logged_and_does_not_raise(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        class _RaisingCloseClient:
            def __init__(self, inner: httpx.AsyncClient) -> None:
                self._inner = inner

            def stream(self, *args: Any, **kwargs: Any) -> Any:
                return self._inner.stream(*args, **kwargs)

            async def aclose(self) -> None:
                raise RuntimeError("close exploded")

        async def factory(url: str) -> Any:
            inner = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"sessionId": _SESSION, "tags": _MATCHING_TAGS}]})))
            return _RaisingCloseClient(inner)

        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")
        outcome = await fetch_trace_observations(
            host=_HOST,
            run_tag=_RUN_TAG,
            node_tag=_NODE_TAG,
            attempt_tag=_ATTEMPT_TAG,
            session_id=_SESSION,
            public_key="pk-lf-test",
            secret_key="sk-lf-secret-value",
            from_start_time=_NOW,
            client_factory=factory,
        )

        assert outcome is ReadbackOutcome.MATCH
        assert "trace_readback.client_close_failed" in caplog.text

    async def test_malformed_json_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not json")

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_invalid_utf8_body_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"\xff\xfe\x00")

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_non_dict_payload_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"sessionId": _SESSION}])

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_missing_data_list_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": "not-a-list"})

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_oversized_response_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"x" * (readback_module.MAX_RESPONSE_BYTES + 1))

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_empty_2xx_body_is_transient(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"")

        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR

    async def test_client_factory_error_is_transient(self, caplog: pytest.LogCaptureFixture) -> None:
        async def _factory(url: str) -> httpx.AsyncClient:
            raise ValueError("refused outbound URL")

        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")
        outcome = await fetch_trace_observations(
            host=_HOST,
            run_tag="farna:run_id=x",
            node_tag="farna:node_id=n",
            attempt_tag="farna:attempt=1",
            session_id=None,
            public_key="pk",
            secret_key="sk-secret",
            from_start_time=_NOW,
            client_factory=_factory,
        )

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR
        assert caplog.records[-1].failure_kind == "network"

    async def test_client_factory_cancellation_propagates(self) -> None:
        async def _factory(url: str) -> httpx.AsyncClient:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await fetch_trace_observations(
                host=_HOST,
                run_tag="farna:run_id=x",
                node_tag="farna:node_id=n",
                attempt_tag="farna:attempt=1",
                session_id=None,
                public_key="pk",
                secret_key="sk-secret",
                from_start_time=_NOW,
                client_factory=_factory,
            )

    async def test_logs_never_contain_credentials_or_response_body(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"detail": "secret-body-marker"})

        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")
        outcome, _clients, _requests = await _fetch(handler)

        assert outcome is ReadbackOutcome.TRANSIENT_ERROR
        assert "sk-lf-secret-value" not in caplog.text
        assert "pk-lf-test" not in caplog.text
        assert "secret-body-marker" not in caplog.text

    async def test_naive_from_start_time_is_formatted_as_utc(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": []})

        naive = datetime(2026, 2, 1, 10, 0)
        outcome, _clients, requests = await _fetch(handler, from_start_time=naive)

        assert outcome is ReadbackOutcome.NO_MATCH
        assert requests[0].url.params["fromStartTime"] == "2026-02-01T10:00:00Z"


class TestReadbackConfigParsing:
    def test_enabled_langfuse_block_with_both_refs_parses(self) -> None:
        parsed = _readback_refs_from_config(
            {
                "agent_trace": {
                    "enabled": True,
                    "provider": "langfuse",
                    "host": " https://langfuse.example.com ",
                    "project_id": " proj-1 ",
                    "read_public_key_ref": "secretref://langfuse-read-public",
                    "read_secret_key_ref": "secretref://langfuse-read-secret",
                }
            }
        )

        assert parsed == ("https://langfuse.example.com", "proj-1", "secretref://langfuse-read-public", "secretref://langfuse-read-secret")

    @pytest.mark.parametrize(
        "config",
        [
            "not-a-dict",
            {},
            {"agent_trace": "corrupt"},
            {"agent_trace": {"enabled": False, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID}},
            {"agent_trace": {"enabled": True, "provider": "other", "host": _HOST, "project_id": _PROJECT_ID, "read_public_key_ref": "secretref://a", "read_secret_key_ref": "secretref://b"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID, "read_public_key_ref": "secretref://a"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID, "read_secret_key_ref": "secretref://b"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID, "read_public_key_ref": "raw-public", "read_secret_key_ref": "secretref://b"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": _HOST, "project_id": _PROJECT_ID, "read_public_key_ref": "secretref://a", "read_secret_key_ref": "raw-secret"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "project_id": _PROJECT_ID, "read_public_key_ref": "secretref://a", "read_secret_key_ref": "secretref://b"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": _HOST, "read_public_key_ref": "secretref://a", "read_secret_key_ref": "secretref://b"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": "https://langfuse.example.com?x=1", "project_id": _PROJECT_ID, "read_public_key_ref": "secretref://a", "read_secret_key_ref": "secretref://b"}},
            {"agent_trace": {"enabled": True, "provider": "langfuse", "host": "javascript:alert(1)", "project_id": _PROJECT_ID, "read_public_key_ref": "secretref://a", "read_secret_key_ref": "secretref://b"}},
        ],
        ids=[
            "not-a-dict",
            "empty-dict",
            "corrupt-block",
            "disabled",
            "other-provider",
            "missing-both-refs",
            "missing-secret-ref",
            "missing-public-ref",
            "raw-public-ref",
            "raw-secret-ref",
            "missing-host",
            "missing-project",
            "host-with-query",
            "non-http-host",
        ],
    )
    def test_incomplete_or_disabled_config_yields_none(self, config: Any) -> None:
        assert _readback_refs_from_config(config) is None


class TestResolveOrgReadCredentials:
    async def test_resolves_both_refs_and_hides_values_from_repr(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "langfuse",
                "host": _HOST,
                "project_id": _PROJECT_ID,
                "read_public_key_ref": "secretref://read-public",
                "read_secret_key_ref": "secretref://read-secret",
            }
        }
        monkeypatch.setattr("farna.db.crud.observability.get_otel_config", AsyncMock(return_value=config))
        backend = MagicMock()
        monkeypatch.setattr(readback_module, "create_secrets_backend", lambda **_kwargs: backend)
        resolve = AsyncMock(side_effect=["pk-lf-public", "sk-lf-secret"])
        monkeypatch.setattr(readback_module, "resolve_credential", resolve)

        credentials = await resolve_org_read_credentials(_FakeSession(), _ORG)

        assert credentials is not None
        assert credentials.host == _HOST
        assert credentials.project_id == _PROJECT_ID
        assert credentials.public_key == "pk-lf-public"
        assert credentials.secret_key == "sk-lf-secret"
        assert "sk-lf-secret" not in repr(credentials)
        assert "pk-lf-public" not in repr(credentials)
        assert resolve.await_count == 2
        assert resolve.await_args_list[0].args[0] is backend

    async def test_missing_read_refs_returns_none_without_touching_vault(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("farna.db.crud.observability.get_otel_config", AsyncMock(return_value={"agent_trace": {"enabled": True, "provider": "langfuse"}}))
        create = MagicMock()
        monkeypatch.setattr(readback_module, "create_secrets_backend", create)

        assert await resolve_org_read_credentials(_FakeSession(), _ORG) is None
        create.assert_not_called()

    async def test_reference_error_returns_none_and_logs_no_secret(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "langfuse",
                "host": _HOST,
                "project_id": _PROJECT_ID,
                "read_public_key_ref": "secretref://missing-key",
                "read_secret_key_ref": "secretref://read-secret",
            }
        }
        monkeypatch.setattr("farna.db.crud.observability.get_otel_config", AsyncMock(return_value=config))
        monkeypatch.setattr(readback_module, "create_secrets_backend", lambda **_kwargs: MagicMock())
        error = CredentialReferenceError("missing-key", "vault key not found in this organisation")
        monkeypatch.setattr(readback_module, "resolve_credential", AsyncMock(side_effect=error))
        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")

        assert await resolve_org_read_credentials(_FakeSession(), _ORG) is None
        assert "trace_readback.credentials_unresolved" in caplog.text

    async def test_unexpected_secret_error_returns_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "langfuse",
                "host": _HOST,
                "project_id": _PROJECT_ID,
                "read_public_key_ref": "secretref://read-public",
                "read_secret_key_ref": "secretref://read-secret",
            }
        }
        monkeypatch.setattr("farna.db.crud.observability.get_otel_config", AsyncMock(return_value=config))
        monkeypatch.setattr(readback_module, "create_secrets_backend", lambda **_kwargs: MagicMock())
        monkeypatch.setattr(readback_module, "resolve_credential", AsyncMock(side_effect=RuntimeError("vault down")))
        caplog.set_level("WARNING", logger="farna.core.langfuse_readback")

        assert await resolve_org_read_credentials(_FakeSession(), _ORG) is None
        assert "trace_readback.credentials_error" in caplog.text

    async def test_cancellation_from_credential_resolution_propagates(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = {
            "agent_trace": {
                "enabled": True,
                "provider": "langfuse",
                "host": _HOST,
                "project_id": _PROJECT_ID,
                "read_public_key_ref": "secretref://read-public",
                "read_secret_key_ref": "secretref://read-secret",
            }
        }
        monkeypatch.setattr("farna.db.crud.observability.get_otel_config", AsyncMock(return_value=config))
        monkeypatch.setattr(readback_module, "create_secrets_backend", lambda **_kwargs: MagicMock())
        monkeypatch.setattr(readback_module, "resolve_credential", AsyncMock(side_effect=asyncio.CancelledError))

        with pytest.raises(asyncio.CancelledError):
            await resolve_org_read_credentials(_FakeSession(), _ORG)


class TestVerifyTraceRefsSweep:
    async def test_sweep_applies_all_transition_outcomes_and_counts(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refs = [
            _ref(uuid.UUID(int=1), status=TRACE_STATUS_SESSION_SEEN, created_at=_OLD),
            _ref(uuid.UUID(int=2), status=TRACE_STATUS_SESSION_SEEN, created_at=_RECENT),
            _ref(uuid.UUID(int=3), status=TRACE_STATUS_SESSION_SEEN, created_at=_OLD),
            _ref(
                uuid.UUID(int=4),
                status=TRACE_STATUS_CONFIRMED,
                created_at=_OLD,
                confirmed_at=_NOW - timedelta(hours=1),
            ),
            _ref(uuid.UUID(int=5), status=TRACE_STATUS_PENDING, created_at=_OLD),
            _ref(uuid.UUID(int=6), status=TRACE_STATUS_CONFIGURED, created_at=_OLD),
        ]
        load_session = _FakeSession([_Result(refs)])
        apply_session = _FakeSession()
        _patch_background_sessions(monkeypatch, [load_session, apply_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )
        readback = AsyncMock(
            side_effect=[
                ReadbackOutcome.MATCH,
                ReadbackOutcome.NO_MATCH,
                ReadbackOutcome.NO_MATCH,
                ReadbackOutcome.NO_MATCH,
                ReadbackOutcome.TRANSIENT_ERROR,
                ReadbackOutcome.MATCH,
            ]
        )

        counts = await verify_trace_refs_sweep(
            MagicMock(),
            org_ids=[_ORG],
            readback=readback,
            now=_NOW,
            budget_seconds=30.0,
        )

        assert counts["orgs_checked"] == 1
        assert counts["refs_checked"] == 6
        assert counts["confirmed"] == 2
        assert counts["pending"] == 1
        assert counts["absent"] == 1
        assert counts["stale"] == 1
        assert counts["transient_errors"] == 1
        assert counts["unchanged"] == 1
        assert len(apply_session.statements) == 6
        first_call = readback.await_args_list[0].kwargs
        assert first_call["host"] == _HOST
        assert first_call["run_tag"] == _RUN_TAG
        assert first_call["node_tag"] == _NODE_TAG
        assert first_call["attempt_tag"] == _ATTEMPT_TAG
        assert first_call["session_id"] == _SESSION
        assert first_call["from_start_time"] == _OLD - timedelta(seconds=READBACK_LOOKBACK_SECONDS)
        assert first_call["public_key"] == "pk"
        assert first_call["secret_key"] == "sk"
        last_call = readback.await_args_list[5].kwargs
        assert last_call["host"] == _HOST

    async def test_sweep_apply_updates_compare_and_set_on_previous_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ref_a = uuid.UUID(int=11)
        ref_b = uuid.UUID(int=12)
        refs = [
            _ref(ref_a, status=TRACE_STATUS_SESSION_SEEN, created_at=_OLD),
            _ref(ref_b, status=TRACE_STATUS_CONFIRMED, created_at=_OLD, confirmed_at=_NOW - timedelta(hours=1)),
        ]
        load_session = _FakeSession([_Result(refs)])
        apply_session = _FakeSession()
        _patch_background_sessions(monkeypatch, [load_session, apply_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )
        readback = AsyncMock(side_effect=[ReadbackOutcome.MATCH, ReadbackOutcome.NO_MATCH])

        await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], readback=readback, now=_NOW)

        assert len(apply_session.statements) == 2
        expected = [
            (ref_a, TRACE_STATUS_SESSION_SEEN, TRACE_STATUS_CONFIRMED),
            (ref_b, TRACE_STATUS_CONFIRMED, TRACE_STATUS_STALE),
        ]
        for statement, (ref_id, previous_status, new_status) in zip(apply_session.statements, expected, strict=True):
            params = statement.compile(dialect=postgresql.dialect()).params
            assert ref_id in params.values()
            assert _ORG in params.values()
            assert previous_status in params.values()
            assert new_status in params.values()

    async def test_sweep_skips_org_without_read_credentials(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session = _FakeSession()
        _patch_background_sessions(monkeypatch, [session])
        monkeypatch.setattr(readback_module, "resolve_org_read_credentials", AsyncMock(return_value=None))
        readback = AsyncMock()

        counts = await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], readback=readback, now=_NOW)

        assert counts["orgs_skipped_no_read_key"] == 1
        assert counts["orgs_checked"] == 0
        assert counts["refs_checked"] == 0
        readback.assert_not_awaited()
        assert not session.statements

    async def test_sweep_selects_only_refs_past_their_status_cadence(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        load_session = _FakeSession([_Result([])])
        _patch_background_sessions(monkeypatch, [load_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )

        counts = await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], now=_NOW)

        assert counts["refs_checked"] == 0
        compiled = load_session.statements[0].compile(dialect=postgresql.dialect())
        params = compiled.params
        scalars = {value for value in params.values() if not isinstance(value, list)}
        expected_cutoffs = {
            _NOW - timedelta(seconds=RECHECK_INTERVAL_SECONDS),
            _NOW - timedelta(seconds=CONFIRMED_RECHECK_INTERVAL_SECONDS),
        }
        assert expected_cutoffs <= scalars
        assert _HOST in scalars
        assert _PROJECT_ID in scalars
        status_groups = [value for value in params.values() if isinstance(value, list)]
        assert list(UNVERIFIED_STATUSES) in status_groups
        assert list(SETTLED_RECHECK_STATUSES) in status_groups
        selected_statuses = {status for group in status_groups for status in group}
        assert TRACE_STATUS_ABSENT not in selected_statuses
        assert TRACE_STATUS_UNVERIFIABLE not in selected_statuses

    async def test_sweep_with_no_candidate_refs_returns_early(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        session = _FakeSession([_Result([])])
        _patch_background_sessions(monkeypatch, [session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )
        readback = AsyncMock()

        counts = await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], readback=readback, now=_NOW)

        assert counts["orgs_checked"] == 0
        assert counts["refs_checked"] == 0
        readback.assert_not_awaited()

    async def test_sweep_stops_at_budget_before_any_org(self, monkeypatch: pytest.MonkeyPatch) -> None:
        called = False

        @asynccontextmanager
        async def _unexpected(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal called
            called = True
            yield _FakeSession()

        monkeypatch.setattr(readback_module, "background_session", _unexpected)

        counts = await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], now=_NOW, budget_seconds=-1.0)

        assert counts["orgs_checked"] == 0
        assert called is False

    async def test_sweep_stops_between_refs_when_deadline_passes(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refs = [
            _ref(uuid.UUID(int=1), status=TRACE_STATUS_SESSION_SEEN),
            _ref(uuid.UUID(int=2), status=TRACE_STATUS_SESSION_SEEN),
        ]
        load_session = _FakeSession([_Result(refs)])
        apply_session = _FakeSession()
        _patch_background_sessions(monkeypatch, [load_session, apply_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )
        ticks = iter([0.0, 0.0, 0.0, 100.0])
        monkeypatch.setattr(readback_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        readback = AsyncMock(return_value=ReadbackOutcome.MATCH)

        counts = await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], readback=readback, now=_NOW, budget_seconds=15.0)

        assert counts["refs_checked"] == 1
        assert counts["confirmed"] == 1
        assert readback.await_count == 1
        assert len(apply_session.statements) == 1

    async def test_sweep_stops_before_first_ref_and_skips_apply_transaction(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refs = [_ref(uuid.UUID(int=1), status=TRACE_STATUS_SESSION_SEEN)]
        load_session = _FakeSession([_Result(refs)])
        _patch_background_sessions(monkeypatch, [load_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )
        ticks = iter([0.0, 0.0, 100.0])
        monkeypatch.setattr(readback_module, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
        readback = AsyncMock()

        counts = await verify_trace_refs_sweep(MagicMock(), org_ids=[_ORG], readback=readback, now=_NOW, budget_seconds=15.0)

        assert counts["refs_checked"] == 0
        readback.assert_not_awaited()

    async def test_sweep_collects_org_ids_when_not_supplied(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org_query_session = _FakeSession([_Result([_ORG])])
        refs = [_ref(uuid.UUID(int=1), status=TRACE_STATUS_SESSION_SEEN)]
        load_session = _FakeSession([_Result(refs)])
        apply_session = _FakeSession()
        _patch_background_sessions(monkeypatch, [load_session, apply_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )

        counts = await verify_trace_refs_sweep(
            lambda: org_query_session,
            readback=AsyncMock(return_value=ReadbackOutcome.MATCH),
            now=_NOW,
        )

        assert counts["orgs_checked"] == 1
        assert counts["confirmed"] == 1

    async def test_sweep_isolates_one_org_failure_and_continues(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        org_a_session = _FakeSession()
        org_b_load = _FakeSession([_Result([_ref(uuid.UUID(int=1), status=TRACE_STATUS_SESSION_SEEN)])])
        org_b_apply = _FakeSession()
        _patch_background_sessions(monkeypatch, [org_a_session, org_b_load, org_b_apply])
        resolve = AsyncMock(side_effect=[RuntimeError("org a boom"), LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")])
        monkeypatch.setattr(readback_module, "resolve_org_read_credentials", resolve)

        counts = await verify_trace_refs_sweep(
            MagicMock(),
            org_ids=[_ORG, _ORG_B],
            readback=AsyncMock(return_value=ReadbackOutcome.MATCH),
            now=_NOW,
        )

        assert counts["errors"] == 1
        assert counts["orgs_checked"] == 1
        assert counts["confirmed"] == 1
        assert resolve.await_count == 2

    async def test_sweep_org_listing_failure_increments_errors(self) -> None:
        def _boom() -> Any:
            raise RuntimeError("org listing down")

        counts = await verify_trace_refs_sweep(_boom, now=_NOW)

        assert counts["errors"] == 1
        assert counts["orgs_checked"] == 0

    async def test_sweep_org_listing_returns_no_orgs(self) -> None:
        org_query_session = _FakeSession([_Result([])])

        counts = await verify_trace_refs_sweep(lambda: org_query_session, now=_NOW)

        assert counts["errors"] == 0
        assert counts["orgs_checked"] == 0

    async def test_sweep_propagates_cancellation_from_readback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        refs = [_ref(uuid.UUID(int=1), status=TRACE_STATUS_SESSION_SEEN)]
        load_session = _FakeSession([_Result(refs)])
        _patch_background_sessions(monkeypatch, [load_session])
        monkeypatch.setattr(
            readback_module,
            "resolve_org_read_credentials",
            AsyncMock(return_value=LangfuseReadCredentials(host=_HOST, project_id=_PROJECT_ID, public_key="pk", secret_key="sk")),
        )

        with pytest.raises(asyncio.CancelledError):
            await verify_trace_refs_sweep(
                MagicMock(),
                org_ids=[_ORG],
                readback=AsyncMock(side_effect=asyncio.CancelledError),
                now=_NOW,
            )

    async def test_sweep_propagates_cancellation_from_org_listing(
        self,
    ) -> None:
        def _cancel() -> Any:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await verify_trace_refs_sweep(_cancel, now=_NOW)
