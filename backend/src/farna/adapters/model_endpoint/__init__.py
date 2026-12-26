"""HTTP binding for the model-endpoint port contract."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import urlparse

import httpx

from farna.core.capability_manifest import CapabilityManifest, load_capability_manifest
from farna.core.conformance_kit import WireReplayResult
from farna.core.ssrf import pinned_async_client_sync
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.reference_bindings import LOOPBACK_GATEWAY_BINDING, named_binding_payload

MAX_PROMPT_CHARS: Final[int] = 4096
MAX_INPUT_CHARS: Final[int] = 4096
DEFAULT_MODEL: Final[str] = "farna-local-gateway"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 5.0
_FIXTURE_PROMPT: Final[str] = "fixture prompt"


class ModelEndpointError(RuntimeError):
    """Named fail-closed error for the HTTP model-endpoint binding."""

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}")


def _error_code_from_payload(payload: Any) -> str:
    if isinstance(payload, Mapping):
        error = payload.get("error")
        if isinstance(error, Mapping):
            code = error.get("code")
            if isinstance(code, str) and code.strip():
                return code
    return "gateway.http_error"


def _usage_map(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ModelEndpointError("gateway.invalid_response", "gateway response has no usage mapping")
    usage: dict[str, Any] = {}
    for key, entry in value.items():
        if isinstance(entry, int | float) and not isinstance(entry, bool):
            usage[str(key)] = entry
        else:
            raise ModelEndpointError("gateway.invalid_response", f"gateway usage field {key!r} is not numeric")
    return usage


class HttpModelEndpointAdapter:
    """Model-endpoint binding issuing real HTTP requests to a configured gateway."""

    adapter_identity = LOOPBACK_GATEWAY_BINDING

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
            raise ModelEndpointError("gateway.invalid_endpoint", f"gateway base URL {base_url!r} is not a plain HTTP(S) endpoint")
        if timeout_seconds <= 0:
            raise ModelEndpointError("gateway.timeout", "gateway timeout_seconds must be positive")
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._headers = dict(headers) if headers is not None else {}
        self._allow_networks = ("127.0.0.1/32", "::1/128") if parsed.hostname in {"127.0.0.1", "::1", "localhost"} else None

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for this binding."""
        return load_capability_manifest(named_binding_payload(Port.MODEL_ENDPOINT, self.adapter_identity))

    def probe(self) -> CapabilityProbeResult:
        """Exercise the binding operations and return observed capabilities."""
        manifest = self.manifest()
        try:
            observed = self.exercise_capabilities()
        except (ModelEndpointError, httpx.HTTPError, OSError) as exc:
            return CapabilityProbeResult(
                port=Port.MODEL_ENDPOINT.value,
                contract_version=manifest.contract_version,
                observed_capabilities=frozenset(),
                succeeded=False,
                detail=str(exc),
            )
        return CapabilityProbeResult(
            port=Port.MODEL_ENDPOINT.value,
            contract_version=manifest.contract_version,
            observed_capabilities=observed,
            succeeded=True,
        )

    def _client(self, timeout_seconds: float | None) -> httpx.AsyncClient:
        timeout = self._timeout_seconds if timeout_seconds is None else timeout_seconds
        if timeout <= 0:
            raise ModelEndpointError("gateway.timeout", "gateway timeout_seconds must be positive")
        return pinned_async_client_sync(
            self._base_url,
            base_url=self._base_url,
            headers=self._headers,
            timeout=timeout,
            allow_networks=self._allow_networks,
        )

    async def _request_async(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        try:
            async with self._client(timeout_seconds) as client:
                response = await client.request(method, path, json=dict(json_body) if json_body is not None else None)
        except ModelEndpointError:
            raise
        except httpx.TimeoutException as exc:
            raise ModelEndpointError("gateway.timeout", f"gateway request {path!r} timed out") from exc
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ModelEndpointError("gateway.unavailable", f"gateway request {path!r} failed: {exc}") from exc
        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            raise ModelEndpointError(_error_code_from_payload(payload), f"gateway request {path!r} returned HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise ModelEndpointError("gateway.invalid_response", f"gateway request {path!r} returned a non-JSON body") from exc

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        return asyncio.run(self._request_async(method, path, json_body=json_body, timeout_seconds=timeout_seconds))

    def _chat_body(self, prompt: str, *, model: str, structured: bool = False) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ModelEndpointError("gateway.invalid_input", "gateway completion requires a non-empty prompt")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ModelEndpointError("gateway.prompt_too_long", f"gateway prompt exceeds {MAX_PROMPT_CHARS} characters")
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if structured:
            body["response_format"] = {"type": "json_object"}
        return body

    def complete(
        self,
        prompt: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Request a chat completion and return model, content and usage."""
        payload = self._request(
            "POST",
            "/v1/chat/completions",
            json_body=self._chat_body(prompt, model=model),
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway completion response is not a mapping")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway completion response has no choices")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        response_model = payload.get("model")
        if not isinstance(content, str) or not isinstance(response_model, str):
            raise ModelEndpointError("gateway.invalid_response", "gateway completion response lacks model or content")
        return {"model": response_model, "content": content, "usage": _usage_map(payload.get("usage"))}

    async def _stream_async(
        self,
        body: dict[str, Any],
        *,
        model: str,
        deadline_seconds: float,
    ) -> dict[str, Any]:
        chunks: list[str] = []
        try:
            async with self._client(deadline_seconds) as client, client.stream("POST", "/v1/chat/completions", json=body) as response:
                if response.status_code >= 400:
                    await response.aread()
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    raise ModelEndpointError(
                        _error_code_from_payload(payload),
                        f"gateway stream request returned HTTP {response.status_code}",
                    )
                async for line in response.aiter_lines():
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    try:
                        event = json.loads(line.removeprefix("data: "))
                    except ValueError as exc:
                        raise ModelEndpointError("gateway.invalid_response", "gateway stream carried a non-JSON event") from exc
                    choices = event.get("choices") if isinstance(event, Mapping) else None
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
                        raise ModelEndpointError("gateway.invalid_response", "gateway stream event has no choices")
                    delta = choices[0].get("delta")
                    content = delta.get("content") if isinstance(delta, Mapping) else None
                    if isinstance(content, str):
                        chunks.append(content)
        except ModelEndpointError:
            raise
        except httpx.TimeoutException as exc:
            raise ModelEndpointError("gateway.timeout", "gateway stream request timed out") from exc
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ModelEndpointError("gateway.unavailable", f"gateway stream request failed: {exc}") from exc
        return {"model": model, "content": "".join(chunks)}

    def stream(
        self,
        prompt: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Request a streamed chat completion and join its content chunks."""
        body = self._chat_body(prompt, model=model)
        body["stream"] = True
        timeout = self._timeout_seconds if timeout_seconds is None else timeout_seconds
        if timeout <= 0:
            raise ModelEndpointError("gateway.timeout", "gateway timeout_seconds must be positive")
        return asyncio.run(self._stream_async(body, model=model, deadline_seconds=timeout))

    def structured(
        self,
        prompt: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Request a JSON-object chat completion and parse its content."""
        payload = self._request(
            "POST",
            "/v1/chat/completions",
            json_body=self._chat_body(prompt, model=model, structured=True),
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway structured response is not a mapping")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway structured response has no choices")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str):
            raise ModelEndpointError("gateway.invalid_response", "gateway structured response lacks content")
        try:
            return {"structured": json.loads(content)}
        except ValueError as exc:
            raise ModelEndpointError("gateway.invalid_response", "gateway structured content is not valid JSON") from exc

    def embeddings(
        self,
        text: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Request an embedding vector for *text*."""
        if not isinstance(text, str) or not text.strip():
            raise ModelEndpointError("gateway.invalid_input", "gateway embeddings requires non-empty input")
        if len(text) > MAX_INPUT_CHARS:
            raise ModelEndpointError("gateway.input_too_long", f"gateway input exceeds {MAX_INPUT_CHARS} characters")
        payload = self._request(
            "POST",
            "/v1/embeddings",
            json_body={"model": model, "input": text},
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway embeddings response is not a mapping")
        response_model = payload.get("model")
        data = payload.get("data")
        if not isinstance(response_model, str) or not isinstance(data, list) or not data or not isinstance(data[0], Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway embeddings response lacks model or data")
        embedding = data[0].get("embedding")
        if not isinstance(embedding, list):
            raise ModelEndpointError("gateway.invalid_response", "gateway embeddings response has no embedding vector")
        return {"model": response_model, "embedding": embedding, "usage": _usage_map(payload.get("usage"))}

    def health(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Return the gateway health payload."""
        payload = self._request("GET", "/health", timeout_seconds=timeout_seconds)
        if not isinstance(payload, Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway health response is not a mapping")
        return dict(payload)

    def models(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Return the gateway model listing."""
        payload = self._request("GET", "/v1/models", timeout_seconds=timeout_seconds)
        listed = payload.get("models") if isinstance(payload, Mapping) else None
        if not isinstance(listed, list):
            raise ModelEndpointError("gateway.invalid_response", "gateway models response has no models list")
        return {"models": list(listed)}

    def usage(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Return the gateway usage payload."""
        payload = self._request("GET", "/v1/usage", timeout_seconds=timeout_seconds)
        if not isinstance(payload, Mapping):
            raise ModelEndpointError("gateway.invalid_response", "gateway usage response is not a mapping")
        return dict(payload)

    def exercise_capabilities(self) -> frozenset[str]:
        """Exercise every declared capability and return the observed set."""
        self.health()
        self.models()
        self.complete("probe prompt")
        self.stream("probe prompt")
        self.structured("probe prompt")
        self.embeddings("probe text")
        self.usage()
        return frozenset(self.manifest().supported_capabilities)

    def replay_wire_fixture(self) -> WireReplayResult:
        """Execute one completion request and return its request and response shapes."""
        body = self._chat_body(_FIXTURE_PROMPT, model=DEFAULT_MODEL)
        payload = self._request("POST", "/v1/chat/completions", json_body=body)
        return WireReplayResult(request={"method": "POST", "path": "/v1/chat/completions", "body": body}, response={"status": 200, "body": payload})


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_INPUT_CHARS",
    "MAX_PROMPT_CHARS",
    "HttpModelEndpointAdapter",
    "ModelEndpointError",
]
