"""Unit tests for the GitLab ``mr_review`` write resource (FAR-2932)."""

import httpx
import pytest
import respx

from farna.connectors.base import ConnectorPayload
from farna.connectors.gitlab import GitLabConnector

TOKEN = "glpat_test_token"
_API = "https://gitlab.com/api/v4"
_TOKEN_INFO = "https://gitlab.com/oauth/token/info"
_FULL_SCOPES = {"scope": ["api"]}


@pytest.fixture
def connector():
    return GitLabConnector(token=TOKEN)


def _mock_scope():
    respx.get(_TOKEN_INFO).mock(return_value=httpx.Response(200, json=_FULL_SCOPES))


@respx.mock
async def test_mr_review_approve(connector):
    _mock_scope()
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/approve").mock(
        return_value=httpx.Response(201, json={"id": 42, "state": "approved"}),
    )
    result = await connector.write(
        ConnectorPayload(
            resource="mr_review",
            data={"project": "group/project", "iid": 7, "decision": "approve"},
        ),
    )
    assert result["decision"] == "approve"
    assert result["id"] == 42


@respx.mock
async def test_mr_review_approve_posts_body_as_note(connector):
    _mock_scope()
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/approve").mock(
        return_value=httpx.Response(201, json={"id": 42, "state": "approved"}),
    )
    note_route = respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/notes").mock(
        return_value=httpx.Response(201, json={"id": 900, "body": "looks good"}),
    )
    result = await connector.write(
        ConnectorPayload(
            resource="mr_review",
            data={"project": "group/project", "iid": 7, "decision": "approve", "body": "looks good"},
        ),
    )
    assert result["decision"] == "approve"
    assert result["id"] == 42
    assert result["note"]["id"] == 900
    assert note_route.called


@respx.mock
async def test_mr_review_request_changes_missing_note_id_uses_deterministic_id(connector):
    # A note response without an id must not fail after the side effect (a
    # retry would duplicate the note); fall back to a deterministic id.
    _mock_scope()
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/unapprove").mock(
        return_value=httpx.Response(201, json={}),
    )
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/notes").mock(
        return_value=httpx.Response(201, json={"body": "reason"}),
    )
    result = await connector.write(
        ConnectorPayload(
            resource="mr_review",
            data={"project": "group/project", "iid": 7, "decision": "request_changes", "body": "reason"},
        ),
    )
    assert result["id"] == "mr-7-request-changes"


@respx.mock
async def test_mr_review_request_changes_propagates_non_404_unapprove_failure(connector):
    # A 403 (or any non-404) unapprove failure is a real refusal to post, NOT
    # "nothing to unapprove" — it must propagate and the note must not post.
    _mock_scope()
    unapprove_route = respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/unapprove").mock(
        return_value=httpx.Response(403, json={"message": "403 Forbidden"}),
    )
    # The note route is deliberately NOT registered: respx fails closed on an
    # unmocked request (assert_all_mocked), so an attempted note POST would abort
    # the test rather than pass — that pins "no note on a refused unapprove"
    # without registering a route that this failure path never exercises (the
    # strict transport policy flags an unused route).
    with pytest.raises(ValueError, match="403"):
        await connector.write(
            ConnectorPayload(
                resource="mr_review",
                data={"project": "group/project", "iid": 7, "decision": "request_changes", "body": "reason"},
            ),
        )
    assert unapprove_route.called


@respx.mock
async def test_mr_review_request_changes_unapproves_and_records_note(connector):
    _mock_scope()
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/unapprove").mock(
        return_value=httpx.Response(201, json={}),
    )
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/notes").mock(
        return_value=httpx.Response(201, json={"id": 555, "body": "reason"}),
    )
    result = await connector.write(
        ConnectorPayload(
            resource="mr_review",
            data={"project": "group/project", "iid": 7, "decision": "request_changes", "body": "reason"},
        ),
    )
    assert result["decision"] == "request_changes"
    assert result["id"] == 555
    assert result["unapproved"] is True


@respx.mock
async def test_mr_review_request_changes_tolerates_missing_approval(connector):
    _mock_scope()
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/unapprove").mock(
        return_value=httpx.Response(404, json={"message": "404 Not found"}),
    )
    respx.post(f"{_API}/projects/group%2Fproject/merge_requests/7/notes").mock(
        return_value=httpx.Response(201, json={"id": 556}),
    )
    result = await connector.write(
        ConnectorPayload(
            resource="mr_review",
            data={"project": "group/project", "iid": 7, "decision": "request_changes", "body": "reason"},
        ),
    )
    assert result["unapproved"] is False
    assert result["id"] == 556


@respx.mock
async def test_mr_review_rejects_unknown_decision(connector):
    _mock_scope()
    with pytest.raises(ValueError, match="'decision' must be one of"):
        await connector.write(
            ConnectorPayload(
                resource="mr_review",
                data={"project": "group/project", "iid": 1, "decision": "maybe"},
            ),
        )


@respx.mock
async def test_mr_review_request_changes_requires_body(connector):
    _mock_scope()
    with pytest.raises(ValueError, match="requires a non-empty 'body'"):
        await connector.write(
            ConnectorPayload(
                resource="mr_review",
                data={"project": "group/project", "iid": 1, "decision": "request_changes"},
            ),
        )
