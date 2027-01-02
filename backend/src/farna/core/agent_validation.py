"""Farna Agents harness, model-class and capability validation helpers.

Centralises the fail-closed checks shared by agent-version publish validation,
graph save validation, snapshot mint and snapshot-pin/dispatch validation:

* the harness target on a harness-kind version must be one of the supported
  ``farna-bootstrapper`` targets (first-party target ``opencodev1``);
* the model class must resolve through the ADR 037 model-class registry path;
* required environment capabilities come from the resolver-merged
  ``resolved_json.requiredEnvironmentCapabilities`` when present, with the
  version column as the legacy fallback;
* an effective EnvironmentProfile advertises the harness token
  (``harness:<target>``) plus every required capability.

The engine knows only the harness id and capability tokens; it never owns
harness file layout or CLI flags. Pure definition checks live in the DB-layer
snapshot-pin module so DB callers can validate without importing core.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from farna.core.agent_composition import AgentCompositionError
from farna.core.model_class_registry import (
    ModelClassResolutionError,
    _read_registry,
    _resolve_model_class_for_node,
    gateway_declaration_from_registry,
)
from farna.db.models.snapshot_agent_pin import (
    AGENT_VERSION_HARNESS_UNSUPPORTED,
    AGENT_VERSION_MODEL_CLASS_MISMATCH,
    AGENT_VERSION_MODEL_CLASS_UNRESOLVED,
    HARNESS_CAPABILITY_PREFIX,
    PROFILE_CAPABILITY_INVALID,
    AgentVersionDefinitionError,
    capability_mismatch_error_code,
    harness_capability_token,
    missing_profile_capabilities,
    required_capabilities_for_pin_entry,
    required_capabilities_for_version,
    supported_harness_targets,
    validate_agent_version_shape_definition,
    validate_capability_tokens_definition,
    validate_harness_target_definition,
    validate_model_class_shape_definition,
    validate_profile_capability_tokens_definition,
)
from farna.settings import get_settings

DEFAULT_AGENT_VERSION_SUBJECT = "agent version"

__all__ = [
    "HARNESS_CAPABILITY_PREFIX",
    "PROFILE_CAPABILITY_INVALID",
    "AgentVersionPublishValidation",
    "AgentVersionValidationError",
    "capability_mismatch_error_code",
    "harness_capability_token",
    "missing_profile_capabilities",
    "required_capabilities_for_pin_entry",
    "required_capabilities_for_version",
    "resolve_model_class_model_id",
    "supported_harness_targets",
    "validate_agent_version_definition",
    "validate_agent_version_for_publish",
    "validate_capability_tokens",
    "validate_harness_target",
    "validate_profile_capability_tokens",
]


class AgentVersionValidationError(AgentCompositionError):
    """Typed fail-closed validation failure for an agent version definition."""

    @property
    def error_code(self) -> str:
        """Alias matching the snapshot-pin binding error surface."""
        return self.code


@dataclass(frozen=True)
class AgentVersionPublishValidation:
    """Validated agent-version publish facts returned by the core helper."""

    kind: str
    harness: str | None
    model_class: str | None
    resolved_model_id: str | None
    required_environment_capabilities: tuple[str, ...]
    required_profile_capabilities: tuple[str, ...]


def _raise_validation_error(exc: AgentVersionDefinitionError) -> AgentVersionValidationError:
    return AgentVersionValidationError(exc.code, exc.detail)


def validate_harness_target(harness: Any, *, subject: str = DEFAULT_AGENT_VERSION_SUBJECT) -> str:
    """Validate a harness-kind version's harness target; fail closed when absent/unsupported."""
    try:
        return validate_harness_target_definition(harness, subject=subject)
    except AgentVersionDefinitionError as exc:
        raise _raise_validation_error(exc) from exc


def validate_capability_tokens(
    capabilities: Iterable[Any],
    *,
    subject: str = DEFAULT_AGENT_VERSION_SUBJECT,
    code: str = "agent_version_capability_invalid",
) -> tuple[str, ...]:
    """Validate required-capability tokens are bounded strings, preserving raw order."""
    try:
        return validate_capability_tokens_definition(capabilities, subject=subject, code=code)
    except AgentVersionDefinitionError as exc:
        raise _raise_validation_error(exc) from exc


def validate_profile_capability_tokens(
    capabilities: Iterable[Any],
    *,
    subject: str = "environment profile",
) -> tuple[str, ...]:
    """Validate an EnvironmentProfile's advertised capability tokens."""
    try:
        return validate_profile_capability_tokens_definition(capabilities, subject=subject)
    except AgentVersionDefinitionError as exc:
        raise _raise_validation_error(exc) from exc


def resolve_model_class_model_id(
    model_class: Any,
    *,
    registry_path: str | None = None,
    subject: str = DEFAULT_AGENT_VERSION_SUBJECT,
) -> str:
    """Resolve *model_class* through the ADR 037 registry path; fail closed."""
    try:
        cleaned = validate_model_class_shape_definition(model_class, subject=subject)
    except AgentVersionDefinitionError as exc:
        raise _raise_validation_error(exc) from exc
    effective_registry_path = registry_path if registry_path is not None else get_settings().model_class_registry_path
    try:
        registry = _read_registry(effective_registry_path)
        gateway = gateway_declaration_from_registry(registry, identifier=str(effective_registry_path))
        resolution = _resolve_model_class_for_node(gateway, registry, cleaned, subject, endpoint=gateway.identifier)
    except ModelClassResolutionError as exc:
        raw_detail = getattr(exc, "detail", None)
        detail = raw_detail if isinstance(raw_detail, str) else str(exc)
        raise AgentVersionValidationError(
            AGENT_VERSION_MODEL_CLASS_UNRESOLVED,
            f"{subject} model_class {cleaned!r} could not be resolved: {detail}",
        ) from exc
    return resolution.served_identity


def validate_agent_version_definition(
    *,
    kind: str,
    harness: str | None,
    model_class: str | None,
    required_environment_capabilities: Iterable[Any] | None = None,
    resolved_json: Mapping[str, Any] | None = None,
    registry_path: str | None = None,
    subject: str = DEFAULT_AGENT_VERSION_SUBJECT,
    resolve_model_class: bool = True,
) -> AgentVersionPublishValidation:
    """Validate kind/harness/model-class/capabilities for an agent version definition."""
    try:
        harness_target, cleaned_model_class, capabilities = validate_agent_version_shape_definition(
            kind=kind,
            harness=harness,
            model_class=model_class,
            required_environment_capabilities=required_environment_capabilities,
            resolved_json=resolved_json,
            subject=subject,
        )
    except AgentVersionDefinitionError as exc:
        raise _raise_validation_error(exc) from exc
    resolved_model_id: str | None = None
    profile_capabilities = capabilities
    if kind == "harness":
        if resolve_model_class:
            resolved_model_id = resolve_model_class_model_id(cleaned_model_class, registry_path=registry_path, subject=subject)
        token = harness_capability_token(cast(str, harness_target))
        if token not in profile_capabilities:
            profile_capabilities = (*capabilities, token)
    return AgentVersionPublishValidation(
        kind=kind,
        harness=harness_target,
        model_class=cleaned_model_class,
        resolved_model_id=resolved_model_id,
        required_environment_capabilities=capabilities,
        required_profile_capabilities=profile_capabilities,
    )


def _resolve_effective_harness(harness: Any, resolved_mapping: Mapping[str, Any] | None, label: str) -> Any:
    if resolved_mapping is None:
        return harness
    resolved_harness = resolved_mapping.get("harness")
    if not isinstance(resolved_harness, str) or not resolved_harness:
        return harness
    if isinstance(harness, str) and harness and harness != resolved_harness:
        raise AgentVersionValidationError(
            AGENT_VERSION_HARNESS_UNSUPPORTED,
            f"{label} harness target {harness!r} conflicts with resolved harness {resolved_harness!r}",
        )
    return harness or resolved_harness


def _resolve_effective_model_class(model_class: Any, resolved_mapping: Mapping[str, Any] | None, label: str) -> Any:
    if resolved_mapping is None:
        return model_class
    resolved_model = resolved_mapping.get("model")
    resolved_model_class = resolved_model.get("modelClass") if isinstance(resolved_model, Mapping) else None
    if not isinstance(resolved_model_class, str) or not resolved_model_class:
        return model_class
    if isinstance(model_class, str) and model_class and model_class != resolved_model_class:
        raise AgentVersionValidationError(
            AGENT_VERSION_MODEL_CLASS_MISMATCH,
            f"{label} model_class {model_class!r} conflicts with resolved model class {resolved_model_class!r}",
        )
    return model_class or resolved_model_class


def _resolve_effective_version_fields(
    version: Any,
    resolved_json: Mapping[str, Any] | None,
    label: str,
) -> tuple[Any, Any, Mapping[str, Any] | None]:
    effective_resolved = resolved_json if resolved_json is not None else getattr(version, "resolved_json", None)
    resolved_mapping = effective_resolved if isinstance(effective_resolved, Mapping) else None
    harness = _resolve_effective_harness(getattr(version, "harness", None), resolved_mapping, label)
    model_class = _resolve_effective_model_class(getattr(version, "model_class", None), resolved_mapping, label)
    return harness, model_class, resolved_mapping


def validate_agent_version_for_publish(
    version: Any,
    *,
    resolved_json: Mapping[str, Any] | None = None,
    registry_path: str | None = None,
    subject: str | None = None,
    resolve_model_class: bool = True,
) -> AgentVersionPublishValidation:
    """Validate a version row/input before publish or preview.

    Usable by the API version service: the returned facts carry the resolved
    model id, validated harness target and effective capability list. Raises
    :class:`AgentVersionValidationError` (an ``AgentCompositionError``) so the
    shared agent route error mapping answers 422.
    """
    label = subject or f"agent version '{getattr(version, 'id', 'unknown')}'"
    harness, model_class, resolved_mapping = _resolve_effective_version_fields(version, resolved_json, label)
    return validate_agent_version_definition(
        kind=str(getattr(version, "kind", "")),
        harness=harness,
        model_class=model_class,
        required_environment_capabilities=getattr(version, "required_environment_capabilities", None),
        resolved_json=resolved_mapping,
        registry_path=registry_path,
        subject=label,
        resolve_model_class=resolve_model_class,
    )
