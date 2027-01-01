"""Model-endpoint profile bindings for the direct-provider and gateway profiles (EGRESS-03).

The endpoint binding supports two real adapter profiles on the closed
``model_endpoint`` port:

* ``direct_provider`` — an OpenAI-compatible direct provider endpoint whose base
  URL is the provider's canonical endpoint (or an explicit operator override);
* ``gateway`` — an external LiteLLM-compatible gateway endpoint addressed by an
  operator-supplied base URL.

Each profile has a closed configuration schema derived from one source here.
The same validation runs at bind time (adapter construction and the egress
broker token mint) and at mint time (the run binding snapshot builder), so a
binding can never carry a configuration the snapshot would reject, or vice
versa. Validated values are normalised (provider lower-cased, base URL resolved
and stripped of trailing slashes) so they pin deterministically in the run
binding snapshot.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, ValidationError

from farna.core.model_backend_endpoints import BaseUrlValidationError, validate_base_url
from farna.core.provider_endpoints import PROVIDER_BASE_URLS
from farna.model_endpoint_capabilities import OPENAI_COMPATIBLE_PROVIDERS

DIRECT_PROVIDER_PROFILE: Final[str] = "direct_provider"
GATEWAY_PROFILE: Final[str] = "gateway"
#: The pipeline ``config_json`` member that selects the run's model-endpoint
#: profile. The API, GraphValidator and run-binding mint all read it through
#: :func:`endpoint_profile_from_pipeline_config` so bind-time and mint-time
#: validation cannot drift.
ENDPOINT_PROFILE_CONFIG_KEY: Final[str] = "endpoint_profile"
ENDPOINT_PROFILES: Final[tuple[str, ...]] = (DIRECT_PROVIDER_PROFILE, GATEWAY_PROFILE)

DIRECT_PROVIDER_ENDPOINT_BINDING: Final[str] = "direct-provider-endpoint"
GATEWAY_ENDPOINT_BINDING: Final[str] = "external-gateway-endpoint"
ENDPOINT_PROFILE_BINDINGS: Final[dict[str, str]] = {
    DIRECT_PROVIDER_PROFILE: DIRECT_PROVIDER_ENDPOINT_BINDING,
    GATEWAY_PROFILE: GATEWAY_ENDPOINT_BINDING,
}
ENDPOINT_BINDING_PROFILES: Final[dict[str, str]] = {binding: profile for profile, binding in ENDPOINT_PROFILE_BINDINGS.items()}

DIRECT_PROVIDER_NAMES: Final[tuple[str, ...]] = tuple(sorted(set(OPENAI_COMPATIBLE_PROVIDERS) & set(PROVIDER_BASE_URLS)))

ERROR_UNKNOWN_PROFILE: Final[str] = "endpoint_profile.unknown_profile"
ERROR_UNKNOWN_BINDING: Final[str] = "endpoint_profile.unknown_binding"
ERROR_INVALID_CONFIGURATION: Final[str] = "endpoint_profile.invalid_configuration"
ERROR_PROVIDER_NOT_SUPPORTED: Final[str] = "endpoint_profile.provider_not_supported"
ERROR_INVALID_ENDPOINT: Final[str] = "endpoint_profile.invalid_endpoint"

_MAX_TIMEOUT_SECONDS: Final[float] = 600.0
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_LOOPBACK_NETWORKS: Final[tuple[str, ...]] = ("127.0.0.1/32", "::1/128")


class EndpointProfileConfigurationError(ValueError):
    """A model-endpoint profile binding or configuration violated its closed schema."""

    def __init__(self, error_code: str, message: str) -> None:
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}")


def _timeout_schema() -> dict[str, Any]:
    return {"type": "number", "exclusiveMinimum": 0, "maximum": _MAX_TIMEOUT_SECONDS}


def _direct_provider_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["profile", "provider"],
        "properties": {
            "profile": {"const": DIRECT_PROVIDER_PROFILE},
            "provider": {"type": "string", "enum": list(DIRECT_PROVIDER_NAMES)},
            "base_url": {"type": "string", "minLength": 1, "maxLength": 2048},
            "timeout_seconds": _timeout_schema(),
        },
    }


def _gateway_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["profile", "base_url"],
        "properties": {
            "profile": {"const": GATEWAY_PROFILE},
            "base_url": {"type": "string", "minLength": 1, "maxLength": 2048},
            "timeout_seconds": _timeout_schema(),
        },
    }


def endpoint_profile_configuration_schemas() -> dict[str, dict[str, Any]]:
    """Return the closed configuration schema for each endpoint profile."""
    return {
        DIRECT_PROVIDER_PROFILE: _direct_provider_schema(),
        GATEWAY_PROFILE: _gateway_schema(),
    }


def endpoint_profile_configuration_schema(profile: str) -> dict[str, Any]:
    """Return the closed configuration schema for one endpoint profile."""
    schema = endpoint_profile_configuration_schemas().get(profile)
    if schema is None:
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_PROFILE, f"unknown endpoint profile {profile!r}; expected one of {ENDPOINT_PROFILES}")
    return schema


def binding_for_profile(profile: str) -> str:
    """Return the named model-endpoint binding identifier for *profile*."""
    binding = ENDPOINT_PROFILE_BINDINGS.get(profile)
    if binding is None:
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_PROFILE, f"unknown endpoint profile {profile!r}; expected one of {ENDPOINT_PROFILES}")
    return binding


def profile_for_binding(binding: str) -> str:
    """Return the endpoint profile for a named model-endpoint binding identifier."""
    profile = ENDPOINT_BINDING_PROFILES.get(binding)
    if profile is None:
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_BINDING, f"unknown endpoint profile binding {binding!r}")
    return profile


def permitted_networks_for_endpoint(base_url: str) -> tuple[str, ...] | None:
    """Return the private CIDR allowlist the endpoint URL is permitted to reach.

    Only loopback endpoints get an explicit, tenant-scoped allowlist (the
    loopback ranges); every other host passes ``None`` and is governed by the
    shared SSRF floor. The profile validator, the endpoint adapter and the
    egress broker proxy all call this ONE function so a URL accepted at bind
    time is reachable at connect time (and vice versa).
    """
    try:
        host = (urlsplit(base_url.strip()).hostname or "").strip("[]").lower()
    except ValueError:
        return None
    return _LOOPBACK_NETWORKS if host in _LOOPBACK_HOSTS else None


def _validate_endpoint_url(value: str, field: str) -> str:
    candidate = value.strip()
    allow_networks = permitted_networks_for_endpoint(candidate)
    try:
        validated = validate_base_url(candidate, allow_insecure_http=allow_networks is not None, allow_networks=allow_networks)
    except BaseUrlValidationError as exc:
        raise EndpointProfileConfigurationError(ERROR_INVALID_ENDPOINT, f"{field}: {exc}") from exc
    return validated.rstrip("/")


def _validate_timeout(raw: Mapping[str, Any], normalized: dict[str, Any]) -> None:
    if "timeout_seconds" in raw:
        normalized["timeout_seconds"] = float(raw["timeout_seconds"])


def _schema_error(exc: ValidationError) -> EndpointProfileConfigurationError:
    path = ".".join(str(part) for part in exc.path) or "<root>"
    return EndpointProfileConfigurationError(ERROR_INVALID_CONFIGURATION, f"endpoint profile configuration {path} is invalid: {exc.message}")


def _normalize_direct_provider(raw: Mapping[str, Any]) -> dict[str, Any]:
    provider = str(raw["provider"]).strip().lower()
    base_url = _validate_endpoint_url(raw["base_url"] if "base_url" in raw else PROVIDER_BASE_URLS[provider], "base_url")
    normalized: dict[str, Any] = {
        "profile": DIRECT_PROVIDER_PROFILE,
        "provider": provider,
        "base_url": base_url,
    }
    _validate_timeout(raw, normalized)
    return normalized


def _normalize_gateway(raw: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {
        "profile": GATEWAY_PROFILE,
        "base_url": _validate_endpoint_url(raw["base_url"], "base_url"),
    }
    _validate_timeout(raw, normalized)
    return normalized


def validate_endpoint_profile_configuration(profile: str, config: Any) -> dict[str, Any]:
    """Validate an endpoint profile configuration against its closed schema and URL rules.

    Returns the normalised configuration (validated values pinned in snapshots).
    Raises :class:`EndpointProfileConfigurationError` with a named error code.
    """
    if not isinstance(profile, str) or profile not in ENDPOINT_PROFILES:
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_PROFILE, f"unknown endpoint profile {profile!r}; expected one of {ENDPOINT_PROFILES}")
    if not isinstance(config, Mapping):
        raise EndpointProfileConfigurationError(ERROR_INVALID_CONFIGURATION, "endpoint profile configuration must be a mapping")
    schema = endpoint_profile_configuration_schema(profile)
    candidate = dict(config)
    if profile == DIRECT_PROVIDER_PROFILE and isinstance(candidate.get("provider"), str):
        candidate["provider"] = candidate["provider"].strip().lower()
    errors = sorted(Draft202012Validator(schema).iter_errors(candidate), key=lambda error: list(error.absolute_path))
    if errors:
        error = errors[0]
        if profile == DIRECT_PROVIDER_PROFILE and list(error.absolute_path) == ["provider"] and error.validator == "enum":
            raise EndpointProfileConfigurationError(
                ERROR_PROVIDER_NOT_SUPPORTED,
                f"provider {str(candidate.get('provider'))!r} is not a supported OpenAI-compatible direct provider endpoint",
            )
        raise _schema_error(error)
    if profile == DIRECT_PROVIDER_PROFILE:
        return _normalize_direct_provider(candidate)
    return _normalize_gateway(candidate)


def validate_binding_configuration(binding_identifier: str, config: Any) -> dict[str, Any]:
    """Validate a configuration against the closed schema of a named model-endpoint binding."""
    return validate_endpoint_profile_configuration(profile_for_binding(binding_identifier), config)


def endpoint_profile_from_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate *config* using its declared ``profile`` member and return it normalised."""
    if not isinstance(config, Mapping):
        raise EndpointProfileConfigurationError(ERROR_INVALID_CONFIGURATION, "endpoint profile configuration must be a mapping")
    profile = config.get("profile")
    if not isinstance(profile, str):
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_PROFILE, "endpoint profile configuration must declare a profile")
    return validate_endpoint_profile_configuration(profile, config)


def endpoint_profile_from_pipeline_config(config_json: Any) -> dict[str, Any] | None:
    """Return the validated, normalised endpoint-profile selection declared in a pipeline ``config_json``.

    ``None`` means no profile is selected (the member is absent or the config is
    not a mapping). A present member is validated fail-closed, so an invalid
    declaration raises :class:`EndpointProfileConfigurationError` rather than
    silently falling back to the default provider table.
    """
    if not isinstance(config_json, Mapping) or ENDPOINT_PROFILE_CONFIG_KEY not in config_json:
        return None
    return endpoint_profile_from_config(config_json[ENDPOINT_PROFILE_CONFIG_KEY])


def resolve_upstream_base_url(credential_name: str, endpoint_profile: Mapping[str, Any] | None, provider_upstream_urls: Mapping[str, str]) -> str:
    """Resolve the upstream base URL for a mediated model call.

    A sealed endpoint profile takes its validated base URL; otherwise the direct
    provider table is used for the selected credential.
    """
    if endpoint_profile:
        validated = endpoint_profile_from_config(endpoint_profile)
        return str(validated["base_url"])
    if credential_name not in provider_upstream_urls:
        raise EndpointProfileConfigurationError(ERROR_UNKNOWN_PROFILE, f"credential {credential_name!r} has no direct provider endpoint")
    return provider_upstream_urls[credential_name]


__all__ = [
    "DIRECT_PROVIDER_ENDPOINT_BINDING",
    "DIRECT_PROVIDER_NAMES",
    "DIRECT_PROVIDER_PROFILE",
    "ENDPOINT_BINDING_PROFILES",
    "ENDPOINT_PROFILES",
    "ENDPOINT_PROFILE_BINDINGS",
    "ENDPOINT_PROFILE_CONFIG_KEY",
    "ERROR_INVALID_CONFIGURATION",
    "ERROR_INVALID_ENDPOINT",
    "ERROR_PROVIDER_NOT_SUPPORTED",
    "ERROR_UNKNOWN_BINDING",
    "ERROR_UNKNOWN_PROFILE",
    "GATEWAY_ENDPOINT_BINDING",
    "GATEWAY_PROFILE",
    "EndpointProfileConfigurationError",
    "binding_for_profile",
    "endpoint_profile_configuration_schema",
    "endpoint_profile_configuration_schemas",
    "endpoint_profile_from_config",
    "endpoint_profile_from_pipeline_config",
    "permitted_networks_for_endpoint",
    "profile_for_binding",
    "resolve_upstream_base_url",
    "validate_binding_configuration",
    "validate_endpoint_profile_configuration",
]
