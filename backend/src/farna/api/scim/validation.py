"""SCIM 2.0 request validation against the resource schema registry.

FastAPI's request models parse the wire types; this module enforces the
protocol rules the registry describes, so validation never depends on a
private per-resource list:

* RFC 7643 section 3 requires a resource's ``schemas`` attribute to name the
  resource's core schema, optionally accompanied by the extension schemas
  declared for that resource type. A missing, wrong-resource or unknown schema
  URN is ``400 invalidValue``.
* RFC 7643 section 4 marks required attributes (``userName`` for a User,
  ``displayName`` for a Group). A required attribute that is absent or blank is
  ``400 invalidValue`` even when the request model would have coerced it.
* RFC 7643 section 7 marks attributes ``readOnly``. A client-supplied readOnly
  attribute (for example ``groups`` on a User) is ``400 mutability``, the same
  keyword the PATCH engine emits. An unknown or unimplemented non-readOnly
  attribute is ignored rather than turning into a server error.
* A PATCH request's ``schemas`` attribute must name the PatchOp protocol schema.

Every refusal is the RFC 7644 error envelope on the SCIM surface - never
FastAPI's 422 body.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import HTTPException, status

from farna.api.scim.errors import (
    SCIM_TYPE_INVALID_VALUE,
    SCIM_TYPE_MUTABILITY,
    scim_error_body,
)
from farna.scim.schema import (
    PATCH_OP_SCHEMA_URN,
    READ_ONLY,
    SCHEMAS,
    ScimAttribute,
    ScimSchema,
)


def _validation_error(detail: str, scim_type: str) -> HTTPException:
    """Build a 400 SCIM error exception carrying the RFC 7644 keyword."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=scim_error_body(status.HTTP_400_BAD_REQUEST, detail, scim_type),
    )


_MISSING = object()


def validate_resource_request(schema: ScimSchema, payload: Mapping[str, Any]) -> None:
    """Validate a SCIM create/replace payload against *schema*.

    Extension attributes travel under their extension schema URN as a top-level
    object (RFC 7643 section 3.3); that object is validated against the
    extension schema with the same required/readOnly rules as the core schema.
    """
    validate_resource_schemas(payload.get("schemas"), schema)
    validate_required_attributes(schema, payload)
    validate_read_only_attributes(schema, payload)
    _validate_extension_objects(schema, payload)


def _validate_extension_objects(schema: ScimSchema, payload: Mapping[str, Any]) -> None:
    for extension in SCHEMAS:
        if not extension.extension or extension.schema_extension_for != schema.resource_type:
            continue
        value = _find_key_case_insensitive(payload, extension.urn)
        if value is _MISSING:
            continue
        if not isinstance(value, Mapping):
            raise _validation_error(
                f"Attribute '{extension.urn}' must be an object",
                SCIM_TYPE_INVALID_VALUE,
            )
        validate_required_attributes(extension, value)
        validate_read_only_attributes(extension, value)


def _find_key_case_insensitive(payload: Mapping[str, Any], name: str) -> Any:
    lowered = name.lower()
    for key, value in payload.items():
        if isinstance(key, str) and key.lower() == lowered:
            return value
    return _MISSING


def validate_resource_schemas(schemas: object, resource_schema: ScimSchema) -> None:
    """Validate the ``schemas`` array names *resource_schema* (and allowed extensions)."""
    allowed = {resource_schema.urn.lower()}
    for candidate in SCHEMAS:
        if candidate.extension and candidate.schema_extension_for == resource_schema.resource_type:
            allowed.add(candidate.urn.lower())
    _validate_schema_entries(
        schemas,
        required_urn=resource_schema.urn,
        allowed_urns=allowed,
        resource_label=f"{resource_schema.resource_type} resource",
    )


def validate_patch_schemas(schemas: object) -> None:
    """Validate a PATCH request's ``schemas`` array names the PatchOp schema."""
    _validate_schema_entries(
        schemas,
        required_urn=PATCH_OP_SCHEMA_URN,
        allowed_urns={PATCH_OP_SCHEMA_URN.lower()},
        resource_label="PatchOp request",
    )


def _validate_schema_entries(
    schemas: object,
    *,
    required_urn: str,
    allowed_urns: set[str],
    resource_label: str,
) -> None:
    entries = _schema_entries(schemas)
    normalized = {entry.lower() for entry in entries}
    for urn in entries:
        if urn.lower() not in allowed_urns:
            raise _validation_error(
                f"Schema '{urn}' is not valid for a {resource_label}",
                SCIM_TYPE_INVALID_VALUE,
            )
    if required_urn.lower() not in normalized:
        raise _validation_error(
            f"The schemas attribute must include '{required_urn}'",
            SCIM_TYPE_INVALID_VALUE,
        )


def _schema_entries(schemas: object) -> list[str]:
    if not isinstance(schemas, Sequence) or isinstance(schemas, (str, bytes, bytearray)):
        raise _validation_error(
            "The schemas attribute must be an array of schema URIs",
            SCIM_TYPE_INVALID_VALUE,
        )
    entries: list[str] = []
    for entry in schemas:
        if not isinstance(entry, str):
            raise _validation_error(
                "The schemas attribute must contain schema URI strings",
                SCIM_TYPE_INVALID_VALUE,
            )
        entries.append(entry)
    return entries


def validate_required_attributes(schema: ScimSchema, payload: Mapping[str, Any]) -> None:
    """Reject a missing or blank client-supplied required attribute.

    Only attributes the client writes are checked: a common attribute (``id``)
    or a readOnly attribute is server-assigned, so it is not a client-required
    input even where the registry marks it ``required``.
    """
    for attribute in schema.attributes:
        if not attribute.required or attribute.common or attribute.mutability == READ_ONLY:
            continue
        value = payload.get(attribute.name)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise _validation_error(f"Attribute '{attribute.name}' is required", SCIM_TYPE_INVALID_VALUE)


def validate_read_only_attributes(schema: ScimSchema, payload: Mapping[str, Any]) -> None:
    """Reject a client-supplied readOnly attribute anywhere in the payload."""
    _reject_read_only_attributes(schema.attributes, payload, prefix="")


def _reject_read_only_attributes(
    attributes: Sequence[ScimAttribute],
    payload: Mapping[str, Any],
    *,
    prefix: str,
) -> None:
    for raw_name, raw_value in payload.items():
        if not isinstance(raw_name, str):
            continue
        attribute = _find_attribute(attributes, raw_name)
        if attribute is None:
            continue
        path = f"{prefix}{attribute.name}"
        if attribute.mutability == READ_ONLY:
            raise _validation_error(
                f"Attribute '{path}' is readOnly and cannot be supplied by the client",
                SCIM_TYPE_MUTABILITY,
            )
        if attribute.sub_attributes:
            _reject_read_only_in_value(attribute, raw_value, path)


def _reject_read_only_in_value(attribute: ScimAttribute, raw_value: Any, path: str) -> None:
    if isinstance(raw_value, Mapping):
        _reject_read_only_attributes(attribute.sub_attributes, raw_value, prefix=f"{path}.")
    elif isinstance(raw_value, list):
        for entry in raw_value:
            if isinstance(entry, Mapping):
                _reject_read_only_attributes(attribute.sub_attributes, entry, prefix=f"{path}.")


def _find_attribute(attributes: Sequence[ScimAttribute], name: str) -> ScimAttribute | None:
    lowered = name.lower()
    return next((attribute for attribute in attributes if attribute.name.lower() == lowered), None)
