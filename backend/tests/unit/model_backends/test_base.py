"""Unit tests for the shared model backend base logic.

Covers ``openai_compatible_health_check`` and ``ModelBackendBase.health_check``,
which are the only shared paths used by every backend but previously had no
direct unit coverage.
"""

import asyncio
import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import pytest
from langchain_core.messages import AIMessage

from farna.model_backends.base import (
    HEALTH_DETAIL_MAX_LENGTH,
    ModelBackendBase,
    _parse_server_time,
    openai_compatible_health_check,
)


@contextmanager
def _patched_http_client(handler):
    """Patch ``httpx.AsyncClient`` so ``.get`` dispatches to ``handler``."""
    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.get = handler
        yield


class _StubBackend(ModelBackendBase):
    """Concrete backend used to exercise the default health_check behaviour."""

    backend_id = "stub/health-check"

    def __init__(self) -> None:
        self._invoke_impl = None

    async def invoke(self, messages, **kwargs):
        if self._invoke_impl is None:
            raise NotImplementedError("invoke not configured")
        return self._invoke_impl()

    def stream(self, messages, tools=None, **kwargs):
        raise NotImplementedError


class TestOpenAICompatibleHealthCheck:
    async def test_success_with_bearer_auth(self):
        async def _handler(url, **kwargs):
            assert url == "https://api.example.com/v1/models"
            assert kwargs["headers"]["Authorization"] == "Bearer sk-test"
            return httpx.Response(200)

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1/",
                api_key="sk-test",
            )
        assert result.ok is True
        assert not result.detail

    async def test_success_with_extra_headers(self):
        captured = {}

        async def _handler(url, **kwargs):
            captured["headers"] = kwargs.get("headers", {})
            return httpx.Response(200)

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key=None,
                extra_headers={"x-api-key": "secret-key", "x-custom": "value"},
            )
        assert result.ok is True
        assert captured["headers"]["x-api-key"] == "secret-key"
        assert captured["headers"]["x-custom"] == "value"
        assert "Authorization" not in captured["headers"]

    async def test_non_success_response_returns_detail(self):
        async def _handler(url, **kwargs):
            return httpx.Response(401, text="Unauthorized credentials")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
            )
        assert result.ok is False
        assert result.detail == "Unauthorized credentials"

    async def test_timeout_returns_timed_out_detail(self):
        def _handler(url, **kwargs):
            raise httpx.TimeoutException("timed out")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
            )
        assert result.ok is False
        assert result.detail == "Health check timed out"

    async def test_http_error_returns_exception_detail(self):
        def _handler(url, **kwargs):
            raise httpx.ConnectError("connection refused")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
            )
        assert result.ok is False
        assert "connection refused" in result.detail

    async def test_long_error_detail_is_truncated(self):
        long_detail = "x" * (HEALTH_DETAIL_MAX_LENGTH + 100)

        async def _handler(request, **kwargs):
            return httpx.Response(500, text=long_detail)

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
            )
        assert result.ok is False
        assert len(result.detail) == HEALTH_DETAIL_MAX_LENGTH

    async def test_invalid_endpoint_value_error_is_a_connection_failure(self):
        """An unbuildable endpoint is a connection failure, not an uncaught error."""
        with patch(
            "farna.model_backends.base.pinned_async_client_sync",
            side_effect=ValueError("invalid base url"),
        ):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
            )
        assert result.ok is False
        assert result.error_kind == "connection"
        assert result.detail == "invalid base url"
        assert result.status_code is None

    async def test_configured_model_present_in_model_list_is_healthy(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}, {"id": "gpt-4o-mini"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_configured_model_absent_from_complete_model_list_is_unhealthy(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is False
        assert result.status_code == 404
        assert "gpt-4o" in result.detail

    async def test_incomplete_model_list_does_not_block_configured_model(self, caplog):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}], "has_more": True})

        with _patched_http_client(_handler), caplog.at_level(logging.WARNING, logger="farna.model_backends.base"):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert "incomplete provider model list" in caplog.text

    async def test_paginated_model_list_follows_after_id_to_find_configured_model(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(kwargs.get("params"))
            if len(calls) == 1:
                return httpx.Response(
                    200,
                    json={"data": [{"id": "gpt-4o-mini"}], "has_more": True, "last_id": "gpt-4o-mini"},
                )
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}], "has_more": False})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert calls == [None, {"after_id": "gpt-4o-mini"}]

    async def test_paginated_model_list_accepts_missing_when_next_page_fails(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                return httpx.Response(200, json={"data": [], "next": "/v1/models?cursor=page2"})
            return httpx.Response(500, text="provider error")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert calls[1] == "https://api.example.com/v1/models?cursor=page2"

    async def test_paging_next_url_follows_to_find_configured_model(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                return httpx.Response(200, json={"data": [], "paging": {"next": "/v1/models?page=2"}})
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert calls == ["https://api.example.com/v1/models", "https://api.example.com/v1/models?page=2"]

    async def test_next_page_token_is_sent_as_page_token(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(kwargs.get("params"))
            if len(calls) == 1:
                return httpx.Response(200, json={"data": [], "nextPageToken": "token-1"})
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert calls == [None, {"pageToken": "token-1"}]

    async def test_unrecognised_next_page_payload_treats_listing_as_incomplete(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                return httpx.Response(200, json={"data": [], "next": "/v1/models?page=2"})
            return httpx.Response(200, text="not json")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert len(calls) == 2

    async def test_external_next_page_url_is_not_followed(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(url)
            return httpx.Response(200, json={"data": [], "next": "https://evil.example/v1/models"})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert len(calls) == 1

    async def test_pagination_stops_after_the_page_cap(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(url)
            return httpx.Response(200, json={"data": [], "next": "/v1/models?page=next"})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert len(calls) == 10

    async def test_latest_alias_matches_undated_listed_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "claude-3-5-sonnet"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="claude-3-5-sonnet-latest",
            )
        assert result.ok is True

    async def test_dated_configured_model_matches_undated_listed_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o-2024-08-06",
            )
        assert result.ok is True

    async def test_dated_configured_model_does_not_match_different_undated_base(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o-2024-08-06",
            )
        assert result.ok is False
        assert result.status_code == 404

    async def test_paging_dict_without_next_is_treated_as_complete(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}], "paging": {}})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_dated_listed_model_matches_undated_configured_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-2024-08-06"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_ollama_latest_tag_matches_untagged_configured_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "llama3:latest"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="llama3",
            )
        assert result.ok is True

    async def test_ollama_latest_tag_matches_configured_tagged_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "llama3"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="llama3:latest",
            )
        assert result.ok is True

    async def test_latest_alias_matches_dated_provider_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "claude-3-5-sonnet-20241022"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="claude-3-5-sonnet-latest",
            )
        assert result.ok is True

    async def test_provider_prefixed_listed_model_matches_tail_id(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "openai/gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_models_list_with_prefixed_names_matches_configured_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"models": [{"name": "models/gemini-2.0-flash"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key=None,
                model_id="gemini-2.0-flash",
            )
        assert result.ok is True

    async def test_unrecognised_models_response_still_accepts_reachability(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, text="not json")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_non_object_models_response_still_accepts_reachability(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json=[{"id": "gpt-4o"}])

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_object_without_model_list_still_accepts_reachability(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": "not-a-list"})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_models_key_is_used_when_data_is_not_a_list(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": "not-a-list", "models": [{"name": "models/m"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key=None,
                model_id="m",
            )
        assert result.ok is True

    async def test_model_list_ignores_non_object_items(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "other"}, {"id": "", "name": ""}, {"foo": "x"}, {"model": "m"}, "not-a-dict"]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is False
        assert result.status_code == 404

    async def test_distinct_dated_listed_model_does_not_match_configured_dated_model(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "claude-3-5-sonnet-20240620"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="claude-3-5-sonnet-20241022",
            )
        assert result.ok is False
        assert result.status_code == 404

    async def test_snake_case_next_page_token_uses_page_token_param(self):
        calls = []

        async def _handler(url, **kwargs):
            calls.append(kwargs.get("params"))
            if len(calls) == 1:
                return httpx.Response(200, json={"data": [], "next_page_token": "tok-2"})
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True
        assert calls == [None, {"page_token": "tok-2"}]

    async def test_provider_404_model_response_stays_unhealthy(self):
        async def _handler(url, **kwargs):
            return httpx.Response(404, text="model not found")

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is False
        assert result.status_code == 404

    async def test_proxy_via_prefers_via_header(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, headers={"via": "proxy/1", "x-forwarded-for": "10.0.0.1"})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check("https://api.example.com/v1", "sk-test")
        assert result.proxy_via == "proxy/1"

    async def test_proxy_via_uses_forwarded_for_when_via_missing(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, headers={"x-forwarded-for": "10.0.0.1"})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check("https://api.example.com/v1", "sk-test")
        assert result.proxy_via == "10.0.0.1"

    async def test_empty_model_id_field_falls_through_to_name_field(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "", "name": "gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_non_string_model_id_field_falls_through_to_name_field(self):
        async def _handler(url, **kwargs):
            return httpx.Response(200, json={"data": [{"id": None, "name": "gpt-4o"}]})

        with _patched_http_client(_handler):
            result = await openai_compatible_health_check(
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                model_id="gpt-4o",
            )
        assert result.ok is True

    async def test_trailing_slash_is_stripped_from_url(self):
        requested_urls = []

        async def _handler(url, **kwargs):
            requested_urls.append(url)
            return httpx.Response(200)

        with _patched_http_client(_handler):
            await openai_compatible_health_check(
                base_url="https://api.example.com/v1///",
                api_key=None,
            )
        assert requested_urls == ["https://api.example.com/v1/models"]


class TestParseServerTime:
    """The clock-drift reading is a bonus: a bad header never fails the probe."""

    def test_malformed_date_header_is_ignored(self):
        assert _parse_server_time(httpx.Headers({"date": "not-a-date"})) is None

    def test_naive_date_header_is_treated_as_utc(self):
        parsed = _parse_server_time(httpx.Headers({"date": "Tue, 03 Nov 2026 10:00:00"}))
        assert parsed == datetime(2026, 11, 3, 10, 0, tzinfo=UTC)

    def test_absent_date_header_is_none(self):
        assert _parse_server_time(httpx.Headers({})) is None


class TestModelBackendBaseHealthCheck:
    async def test_success_when_invoke_succeeds(self):
        backend = _StubBackend()
        backend._invoke_impl = lambda: AIMessage(content="pong")
        result = await backend.health_check()
        assert result.ok is True
        assert not result.detail

    async def test_timeout_returns_timed_out_detail(self):
        backend = _StubBackend()

        async def _slow(*args, **kwargs):
            raise TimeoutError("timed out")

        backend.invoke = _slow
        result = await backend.health_check()
        assert result.ok is False
        assert result.detail == "Health check timed out"

    async def test_generic_exception_returns_detail(self):
        backend = _StubBackend()

        async def _boom(*args, **kwargs):
            raise RuntimeError("connection reset")

        backend.invoke = _boom
        result = await backend.health_check()
        assert result.ok is False
        assert result.detail == "connection reset"

    async def test_cancelled_error_is_propagated(self):
        backend = _StubBackend()

        async def _cancel(*args, **kwargs):
            raise asyncio.CancelledError

        backend.invoke = _cancel
        with pytest.raises(asyncio.CancelledError):
            await backend.health_check()

    async def test_exception_detail_is_truncated(self):
        backend = _StubBackend()

        async def _boom(*args, **kwargs):
            raise RuntimeError("x" * (HEALTH_DETAIL_MAX_LENGTH + 100))

        backend.invoke = _boom
        result = await backend.health_check()
        assert result.ok is False
        assert len(result.detail) == HEALTH_DETAIL_MAX_LENGTH
