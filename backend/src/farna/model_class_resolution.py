"""Mint-time model class resolution against a gateway's declared served classes.

SNAP-03. A model endpoint gateway declares the capability classes it
serves as concrete model identities, plus any class for which it declares a
fallback identity. Class resolution happens at mint and maps a requested model
class to a concrete served identity with an origin:

* a class the gateway serves resolves to its declared served identity with the
  ``gateway_served_class`` origin;
* a class the gateway does not serve but for which a fallback is declared
  proceeds only through that declared fallback with the ``declared_fallback``
  origin;
* a class the gateway does not serve with no declared fallback fails closed
  with the named ``model_endpoint.model_class_not_served`` error — there is no
  silent substitution.

Neutral leaf shared by the model-class registry read (``farna.core``) and the
run binding snapshot builder. The gateway refusal leaf is named
``GatewayModelClassNotServedError`` so it cannot be confused with the canonical
API-facing ``farna.core.model_class_registry.ModelClassNotServedError``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

MODEL_CLASS_NOT_SERVED_ERROR_CODE = "model_endpoint.model_class_not_served"
SERVED_CLASS_ORIGIN = "gateway_served_class"
DECLARED_FALLBACK_ORIGIN = "declared_fallback"
MODEL_CLASS_SERVED_ORIGIN_VALUES: tuple[str, ...] = (SERVED_CLASS_ORIGIN, DECLARED_FALLBACK_ORIGIN)

# Node metadata keys baked at snapshot mint and consumed by the binding
# snapshot builder. They live here so producer and consumer share one spelling.
MODEL_REQUESTED_CLASS_METADATA_KEY = "_model_requested_class"
MODEL_SERVED_IDENTITY_METADATA_KEY = "_model_served_identity"
MODEL_SERVED_ORIGIN_METADATA_KEY = "_model_served_origin"


def _normalised_class_map(values: Any, *, field_name: str) -> dict[str, str]:
    if not isinstance(values, Mapping):
        raise ValueError(f"Model class gateway declaration {field_name} must be a mapping.")
    normalised: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"Model class gateway declaration {field_name} requires non-empty class names.")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Model class gateway declaration {field_name} requires a non-empty served identity for class '{key}'.")
        normalised[key.strip()] = value.strip()
    return normalised


@dataclass(frozen=True, slots=True)
class ModelClassGatewayDeclaration:
    """Closed declaration of what model classes one endpoint gateway serves."""

    identifier: str
    served_classes: Mapping[str, str]
    declared_fallbacks: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.identifier, str) or not self.identifier.strip():
            raise ValueError("Model class gateway declaration requires a non-empty identifier.")
        object.__setattr__(self, "identifier", self.identifier.strip())
        object.__setattr__(self, "served_classes", _normalised_class_map(self.served_classes, field_name="served_classes"))
        object.__setattr__(self, "declared_fallbacks", _normalised_class_map(self.declared_fallbacks, field_name="declared_fallbacks"))

    @property
    def declared_classes(self) -> tuple[str, ...]:
        """Every class the gateway declares as served or as having a fallback."""
        return tuple(sorted(set(self.served_classes) | set(self.declared_fallbacks)))


@dataclass(frozen=True, slots=True)
class ModelClassResolution:
    """Resolved served identity and origin for one requested model class."""

    requested_class: str
    served_identity: str
    origin: str
    gateway_identifier: str


class GatewayModelClassNotServedError(RuntimeError):
    """Gateway-level fail-closed refusal: the gateway does not serve the class.

    This neutral leaf is raised by :func:`resolve_model_class` and carries no
    HTTP semantics. The API-facing :class:`farna.core.model_class_registry.ModelClassNotServedError`
    subclasses ``ModelClassResolutionError`` (itself an ``HTTPException``) and
    is the single canonical class raised from snapshot mint; the registry wraps
    this leaf into that canonical error so no handler can miss it by catching
    the wrong class.
    """

    error_code = MODEL_CLASS_NOT_SERVED_ERROR_CODE

    def __init__(
        self,
        *,
        requested_class: str,
        endpoint: str,
        known_classes: Iterable[str] = (),
    ) -> None:
        self.requested_class = requested_class
        self.endpoint = endpoint
        self.error_code = MODEL_CLASS_NOT_SERVED_ERROR_CODE
        known = tuple(known_classes)
        known_suffix = f" (declared classes: {', '.join(known)})" if known else ""
        super().__init__(f"Model class '{requested_class}' is not served by model endpoint gateway '{endpoint}'{known_suffix} and declares no fallback — mint refused with no substitution ({self.error_code}).")


def resolve_model_class(
    declaration: ModelClassGatewayDeclaration,
    requested_class: str,
    *,
    endpoint: str | None = None,
) -> ModelClassResolution:
    """Resolve one requested class against a gateway's declared served classes."""
    if not isinstance(requested_class, str) or not requested_class.strip():
        raise ValueError("requested model class must be a non-empty string")
    class_name = requested_class.strip()
    endpoint_label = (endpoint or "").strip() or declaration.identifier
    served_identity = declaration.served_classes.get(class_name)
    if served_identity is not None:
        return ModelClassResolution(
            requested_class=class_name,
            served_identity=served_identity,
            origin=SERVED_CLASS_ORIGIN,
            gateway_identifier=declaration.identifier,
        )
    fallback_identity = declaration.declared_fallbacks.get(class_name)
    if fallback_identity is not None:
        return ModelClassResolution(
            requested_class=class_name,
            served_identity=fallback_identity,
            origin=DECLARED_FALLBACK_ORIGIN,
            gateway_identifier=declaration.identifier,
        )
    raise GatewayModelClassNotServedError(
        requested_class=class_name,
        endpoint=endpoint_label,
        known_classes=declaration.declared_classes,
    )


__all__ = [
    "DECLARED_FALLBACK_ORIGIN",
    "MODEL_CLASS_NOT_SERVED_ERROR_CODE",
    "MODEL_CLASS_SERVED_ORIGIN_VALUES",
    "MODEL_REQUESTED_CLASS_METADATA_KEY",
    "MODEL_SERVED_IDENTITY_METADATA_KEY",
    "MODEL_SERVED_ORIGIN_METADATA_KEY",
    "SERVED_CLASS_ORIGIN",
    "GatewayModelClassNotServedError",
    "ModelClassGatewayDeclaration",
    "ModelClassResolution",
    "resolve_model_class",
]
