"""HTTP model-endpoint adapter for the named loopback-http-model-endpoint binding.

Issues HTTP requests to an OpenAI-compatible model endpoint for completions,
streaming, structured output, embeddings, model listing, usage and health via
the closed model-endpoint capability contract.
"""

from __future__ import annotations

import asyncio
import json
import math
import ssl
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import urlparse

import httpx

from farna.core.capability_manifest import CapabilityManifest, load_capability_manifest
from farna.core.conformance_kit import WireReplayResult
from farna.core.model_endpoint_contract import DEFAULT_MODEL, DEFAULT_TIMEOUT_SECONDS, MAX_INPUT_CHARS, MAX_PROMPT_CHARS
from farna.core.ssrf import default_trust_env, pinned_async_client_sync
from farna.endpoint_profiles import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    DIRECT_PROVIDER_PROFILE,
    GATEWAY_ENDPOINT_BINDING,
    GATEWAY_PROFILE,
    validate_endpoint_profile_configuration,
)
from farna.port_contracts import Port
from farna.ports import CapabilityProbeResult
from farna.reference_bindings import LOOPBACK_GATEWAY_BINDING, named_binding_payload

_FIXTURE_PROMPT: Final[str] = "fixture prompt"
_INVALID_RESPONSE_CODE: Final[str] = "gateway.invalid_response"
_INVALID_TIMEOUT_CODE: Final[str] = "gateway.invalid_timeout"
_INVALID_ENDPOINT_CODE: Final[str] = "gateway.invalid_endpoint"
_INVALID_TIMEOUT_DETAIL: Final[str] = "gateway timeout_seconds must be positive and finite"
_CHAT_COMPLETIONS_PATH: Final[str] = "/v1/chat/completions"
_PROBE_PROMPT: Final[str] = "probe prompt"
_COMPLETION_CACHE_MAX_ENTRIES: Final[int] = 128


class ModelEndpointError(RuntimeError):
    """Named model-endpoint failure carrying an error_code."""

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}")


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return True if isinstance(value, int) else math.isfinite(value)


def _resolve_timeout(value: object, default: float) -> float:
    timeout = default if value is None else value
    if isinstance(timeout, bool) or not isinstance(timeout, int | float):
        raise ModelEndpointError(_INVALID_TIMEOUT_CODE, _INVALID_TIMEOUT_DETAIL)
    try:
        numeric = float(timeout)
    except OverflowError as exc:
        raise ModelEndpointError(_INVALID_TIMEOUT_CODE, _INVALID_TIMEOUT_DETAIL) from exc
    if numeric <= 0 or not math.isfinite(numeric):
        raise ModelEndpointError(_INVALID_TIMEOUT_CODE, _INVALID_TIMEOUT_DETAIL)
    return numeric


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
        raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway response has no usage mapping")
    usage: dict[str, Any] = {}
    for key, entry in value.items():
        if _finite_number(entry):
            usage[str(key)] = entry
        else:
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, f"gateway usage field {key!r} is not numeric")
    return usage


def _valid_embedding(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    return not any(not _finite_number(entry) for entry in value)


def _stream_event_content(payload_text: str) -> str | None:
    try:
        event = json.loads(payload_text)
    except ValueError as exc:
        raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway stream carried a non-JSON event") from exc
    choices = event.get("choices") if isinstance(event, Mapping) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway stream event has no choices")
    delta = choices[0].get("delta")
    content = delta.get("content") if isinstance(delta, Mapping) else None
    return content if isinstance(content, str) else None


class HttpModelEndpointAdapter:
    """HTTP adapter for an OpenAI-compatible model endpoint."""

    adapter_identity = LOOPBACK_GATEWAY_BINDING

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        try:
            parsed = urlparse(base_url)
        except ValueError as exc:
            raise ModelEndpointError(_INVALID_ENDPOINT_CODE, f"gateway base URL {base_url!r} is invalid: {exc}") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
            raise ModelEndpointError(_INVALID_ENDPOINT_CODE, f"gateway base URL {base_url!r} is not a plain HTTP(S) endpoint")
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = _resolve_timeout(timeout_seconds, DEFAULT_TIMEOUT_SECONDS)
        self._headers = dict(headers) if headers is not None else {}
        self._allow_networks = ("127.0.0.1/32", "::1/128") if parsed.hostname in {"127.0.0.1", "::1", "localhost"} else None
        self._ssl_context: ssl.SSLContext | None = None
        self._completion_cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest for the model-endpoint binding."""
        return load_capability_manifest(named_binding_payload(Port.MODEL_ENDPOINT, self.adapter_identity))

    def probe(self) -> CapabilityProbeResult:
        """Exercise the endpoint operations and report the observed capability probe."""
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
        timeout = _resolve_timeout(timeout_seconds, self._timeout_seconds)
        if self._ssl_context is None:
            self._ssl_context = httpx.create_ssl_context(verify=True, trust_env=default_trust_env())
        return pinned_async_client_sync(
            self._base_url,
            base_url=self._base_url,
            headers=self._headers,
            timeout=timeout,
            verify=self._ssl_context,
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
        except (httpx.HTTPError, OSError) as exc:
            raise ModelEndpointError("gateway.unavailable", f"gateway request {path!r} failed: {exc}") from exc
        except ValueError as exc:
            raise ModelEndpointError(_INVALID_ENDPOINT_CODE, f"gateway endpoint {self._base_url!r} was refused: {exc}") from exc
        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            raise ModelEndpointError(_error_code_from_payload(payload), f"gateway request {path!r} returned HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, f"gateway request {path!r} returned a non-JSON body") from exc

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
        """Return the model completion for a prompt."""
        if timeout_seconds is not None:
            _resolve_timeout(timeout_seconds, self._timeout_seconds)
        body = self._chat_body(prompt, model=model)
        cache_key = (model, prompt)
        cached = self._completion_cache.get(cache_key)
        if cached is not None:
            self._completion_cache.move_to_end(cache_key)
            return {"model": cached["model"], "content": cached["content"], "usage": dict(cached["usage"])}
        payload = self._request("POST", _CHAT_COMPLETIONS_PATH, json_body=body, timeout_seconds=timeout_seconds)
        if not isinstance(payload, Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway completion response is not a mapping")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway completion response has no choices")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        response_model = payload.get("model")
        if not isinstance(content, str) or not isinstance(response_model, str):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway completion response lacks model or content")
        usage = _usage_map(payload.get("usage"))
        result: dict[str, Any] = {"model": response_model, "content": content, "usage": usage}
        self._completion_cache[cache_key] = result
        if len(self._completion_cache) > _COMPLETION_CACHE_MAX_ENTRIES:
            self._completion_cache.popitem(last=False)
        return {"model": response_model, "content": content, "usage": dict(usage)}

    async def _stream_http_error(self, response: httpx.Response) -> ModelEndpointError:
        await response.aread()
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return ModelEndpointError(
            _error_code_from_payload(payload),
            f"gateway stream request returned HTTP {response.status_code}",
        )

    async def _stream_async(
        self,
        body: dict[str, Any],
        *,
        model: str,
        deadline_seconds: float,
    ) -> dict[str, Any]:
        chunks: list[str] = []
        saw_event = False
        try:
            async with self._client(deadline_seconds) as client, client.stream("POST", _CHAT_COMPLETIONS_PATH, json=body) as response:
                if response.status_code >= 400:
                    raise await self._stream_http_error(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload_text = line.removeprefix("data:").strip()
                    if payload_text == "[DONE]":
                        continue
                    saw_event = True
                    content = _stream_event_content(payload_text)
                    if content is not None:
                        chunks.append(content)
        except ModelEndpointError:
            raise
        except httpx.TimeoutException as exc:
            raise ModelEndpointError("gateway.timeout", "gateway stream request timed out") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise ModelEndpointError("gateway.unavailable", f"gateway stream request failed: {exc}") from exc
        except ValueError as exc:
            raise ModelEndpointError(_INVALID_ENDPOINT_CODE, f"gateway endpoint {self._base_url!r} was refused: {exc}") from exc
        if not saw_event:
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway stream response carried no data events")
        return {"model": model, "content": "".join(chunks)}

    def stream(
        self,
        prompt: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Return the streamed model completion for a prompt."""
        body = self._chat_body(prompt, model=model)
        body["stream"] = True
        timeout = _resolve_timeout(timeout_seconds, self._timeout_seconds)
        return asyncio.run(self._stream_async(body, model=model, deadline_seconds=timeout))

    def structured(
        self,
        prompt: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Return the structured JSON completion for a prompt."""
        payload = self._request(
            "POST",
            _CHAT_COMPLETIONS_PATH,
            json_body=self._chat_body(prompt, model=model, structured=True),
            timeout_seconds=timeout_seconds,
        )
        if not isinstance(payload, Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway structured response is not a mapping")
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway structured response has no choices")
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway structured response lacks content")
        try:
            parsed = json.loads(content)
        except ValueError as exc:
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway structured content is not valid JSON") from exc
        if not isinstance(parsed, Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway structured content is not a JSON object")
        return {"structured": dict(parsed)}

    def embeddings(
        self,
        text: str,
        *,
        model: str = DEFAULT_MODEL,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Return the embedding vector and usage for input text."""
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
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway embeddings response is not a mapping")
        response_model = payload.get("model")
        data = payload.get("data")
        if not isinstance(response_model, str) or not isinstance(data, list) or not data or not isinstance(data[0], Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway embeddings response lacks model or data")
        embedding = data[0].get("embedding")
        if not _valid_embedding(embedding):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway embeddings response has no valid embedding vector")
        return {"model": response_model, "embedding": embedding, "usage": _usage_map(payload.get("usage"))}

    def health(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Return the endpoint health payload."""
        payload = self._request("GET", "/health", timeout_seconds=timeout_seconds)
        if not isinstance(payload, Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway health response is not a mapping")
        return dict(payload)

    def models(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Return the endpoint model-list payload."""
        payload = self._request("GET", "/v1/models", timeout_seconds=timeout_seconds)
        listed = payload.get("models") if isinstance(payload, Mapping) else None
        if not isinstance(listed, list):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway models response has no models list")
        return {"models": list(listed)}

    def usage(self, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """Return the endpoint usage payload."""
        payload = self._request("GET", "/v1/usage", timeout_seconds=timeout_seconds)
        if not isinstance(payload, Mapping):
            raise ModelEndpointError(_INVALID_RESPONSE_CODE, "gateway usage response is not a mapping")
        return dict(payload)

    def exercise_capabilities(self) -> frozenset[str]:
        """Exercise endpoint operations and return the capabilities actually observed."""
        observed: set[str] = set()
        self.health()
        observed.add("health.probe")
        self.models()
        observed.add("model.list")
        self.complete(_PROBE_PROMPT)
        observed.add("completion.invoke")
        self.stream(_PROBE_PROMPT)
        observed.add("completion.stream")
        self.structured(_PROBE_PROMPT)
        observed.add("completion.structured")
        self.embeddings("probe text")
        observed.add("embeddings.create")
        self.usage()
        observed.add("usage.report")
        return frozenset(observed)

    def replay_wire_fixture(self) -> WireReplayResult:
        """Issue the fixture completion request and return its wire fixture."""
        body = self._chat_body(_FIXTURE_PROMPT, model=DEFAULT_MODEL)
        payload = self._request("POST", _CHAT_COMPLETIONS_PATH, json_body=body)
        return WireReplayResult(request={"method": "POST", "path": _CHAT_COMPLETIONS_PATH, "body": body}, response={"status": 200, "body": payload})


class _EndpointProfileAdapter(HttpModelEndpointAdapter):
    """Base for the two real endpoint-profile bindings (EGRESS-03).

    The profile configuration is validated against the closed profile schema at
    bind time (construction). The same validator runs at mint time in the
    binding-snapshot builder, and the normalised values are pinned there.
    """

    adapter_profile: str = ""

    def __init__(self, config: Mapping[str, Any]) -> None:
        normalized = validate_endpoint_profile_configuration(self.adapter_profile, config)
        self._profile_config = normalized
        timeout = normalized.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        super().__init__(str(normalized["base_url"]), timeout_seconds=float(timeout))

    @property
    def endpoint_profile(self) -> str:
        """The endpoint profile this adapter binds."""
        return self.adapter_profile

    @property
    def profile_config(self) -> dict[str, Any]:
        """A copy of the normalised profile configuration validated at bind time."""
        return dict(self._profile_config)

    def manifest(self) -> CapabilityManifest:
        """Return the closed capability manifest declared for this profile binding."""
        return load_capability_manifest(named_binding_payload(Port.MODEL_ENDPOINT, self.adapter_identity))


class DirectProviderEndpointAdapter(_EndpointProfileAdapter):
    """Direct-provider endpoint profile binding (OpenAI-compatible provider endpoint)."""

    adapter_identity = DIRECT_PROVIDER_ENDPOINT_BINDING
    adapter_profile = DIRECT_PROVIDER_PROFILE


class GatewayEndpointAdapter(_EndpointProfileAdapter):
    """External gateway endpoint profile binding (LiteLLM-compatible URL)."""

    adapter_identity = GATEWAY_ENDPOINT_BINDING
    adapter_profile = GATEWAY_PROFILE


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_INPUT_CHARS",
    "MAX_PROMPT_CHARS",
    "DirectProviderEndpointAdapter",
    "GatewayEndpointAdapter",
    "HttpModelEndpointAdapter",
    "ModelEndpointError",
]
