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
  ``400 invalidValue`` even when the request model would have coerced it. A
  required sub-attribute of a multi-valued complex attribute
  (``members.value``) is enforced for every entry, and attribute names match
  case-insensitively (RFC 7643 section 2.1).
* RFC 7644 sections 3.3 and 3.5.1 allow a client to send all attributes on
  create and replace regardless of mutability, and require a readOnly value to
  be ignored. An unknown or unimplemented non-readOnly attribute is ignored
  rather than turning into a server error. PATCH keeps its ``400 mutability``
  rejection in the PATCH engine.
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
    scim_error_body,
)
from farna.scim.schema import (
    PATCH_OP_SCHEMA_URN,
    READ_ONLY,
    SCHEMAS,
    SCIM_STRING_MAX_LENGTH,
    TYPE_COMPLEX,
    USER_SCHEMA,
    ScimAttribute,
    ScimSchema,
)

# ── Case-insensitive write-key canonicalisation (RFC 7643 section 2.1) ──
#
# SCIM attribute names are case-insensitive, but the wire payload a client
# sends may use any casing. Request models and the PATCH engine therefore
# canonicalise KEYS to the registry's attribute-name case before the payload is
# validated or persisted, while attribute VALUES and identity keys
# (userName, email values, member ids, schema URN values, ...) are left exactly
# as supplied. Unknown keys are preserved untouched so existing unknown-attribute
# handling (ignore on create/replace, 400 invalidPath on PATCH) still applies.


def _is_populated(value: Any) -> bool:
    """Whether *value* carries content (mirrors :func:`find_attribute_value`)."""
    if value is None:
        return False
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _put_canonical(target: dict[Any, Any], key: Any, value: Any) -> None:
    """Insert *key*, preferring a populated value over an empty duplicate."""
    if key not in target:
        target[key] = value
        return
    if not _is_populated(target[key]) and _is_populated(value):
        target[key] = value


def _canonicalise_complex_value(attribute: ScimAttribute, value: Any) -> Any:
    if not attribute.sub_attributes:
        return value
    if isinstance(value, list):
        return [canonicalize_object_keys(item, attribute.sub_attributes) if isinstance(item, Mapping) else item for item in value]
    if isinstance(value, Mapping):
        return canonicalize_object_keys(value, attribute.sub_attributes)
    return value


def canonicalize_object_keys(payload: Mapping[Any, Any], attributes: Sequence[ScimAttribute]) -> dict[Any, Any]:
    """Return *payload* with every key matching *attributes* in canonical case.

    Sub-attributes of complex attributes are canonicalised recursively (a list
    of entries, a single complex object, or the multi-valued email/member
    entries). Unknown keys keep their original spelling.
    """
    by_lower = {attribute.name.lower(): attribute for attribute in attributes}
    result: dict[Any, Any] = {}
    for raw_key, raw_value in payload.items():
        if not isinstance(raw_key, str):
            _put_canonical(result, raw_key, raw_value)
            continue
        attribute = by_lower.get(raw_key.lower())
        if attribute is None:
            _put_canonical(result, raw_key, raw_value)
            continue
        _put_canonical(result, attribute.name, _canonicalise_complex_value(attribute, raw_value))
    return result


def canonicalize_named_keys(payload: Mapping[Any, Any], names: Mapping[str, str]) -> dict[Any, Any]:
    """Return *payload* with keys remapped through a lower-case -> canonical map."""
    result: dict[Any, Any] = {}
    for raw_key, raw_value in payload.items():
        if not isinstance(raw_key, str):
            _put_canonical(result, raw_key, raw_value)
            continue
        _put_canonical(result, names.get(raw_key.lower(), raw_key), raw_value)
    return result


def canonicalize_resource_payload(
    payload: Mapping[Any, Any],
    schema: ScimSchema,
    *,
    extensions: Sequence[ScimSchema] = (),
) -> dict[Any, Any]:
    """Canonicalise a User/Group create or replace request body's attribute keys.

    Handles the core attribute names, the ``schemas`` key, each declared
    extension schema URN key and every nested complex object (``name``,
    ``emails`` entries, ``members`` entries, the extension object and
    ``manager``). Values are never rewritten.
    """
    by_lower = {attribute.name.lower(): attribute for attribute in schema.attributes}
    extensions_by_urn = {extension.urn.lower(): extension for extension in extensions}
    result: dict[Any, Any] = {}
    for raw_key, raw_value in payload.items():
        if not isinstance(raw_key, str):
            _put_canonical(result, raw_key, raw_value)
            continue
        lowered = raw_key.lower()
        if lowered == "schemas":
            _put_canonical(result, "schemas", raw_value)
            continue
        extension = extensions_by_urn.get(lowered)
        if extension is not None:
            value = canonicalize_object_keys(raw_value, extension.attributes) if isinstance(raw_value, Mapping) else raw_value
            _put_canonical(result, extension.urn, value)
            continue
        attribute = by_lower.get(lowered)
        if attribute is not None:
            _put_canonical(result, attribute.name, _canonicalise_complex_value(attribute, raw_value))
            continue
        _put_canonical(result, raw_key, raw_value)
    return result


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
    extension schema with the same required rules as the core schema.
    """
    validate_resource_schemas(payload.get("schemas"), schema)
    validate_required_attributes(schema, payload)
    validate_attribute_lengths(schema, payload)
    _validate_combined_name_length(schema, payload)
    _validate_extension_objects(schema, payload)


def _validate_combined_name_length(schema: ScimSchema, payload: Mapping[str, Any]) -> None:
    """Reject a client-supplied givenName/familyName pair whose joined name overflows.

    Each name part is individually bounded to 255 characters, but the account
    display name derives from joining them (``"given family"``), so two valid
    255-character parts combine to 511 and would fail at the database as a
    DataError (503) instead of an RFC 7644 ``400 invalidValue``.
    """
    if schema.urn != USER_SCHEMA.urn:
        return
    name = find_attribute_value(payload, "name")
    if not isinstance(name, Mapping):
        return
    given = find_attribute_value(name, "givenName")
    family = find_attribute_value(name, "familyName")
    if not isinstance(given, str) or not isinstance(family, str):
        return
    if not given or not family:
        return
    if len(given) + 1 + len(family) > SCIM_STRING_MAX_LENGTH:
        raise _validation_error(
            f"Attribute 'name' combined givenName and familyName exceeds the maximum length of {SCIM_STRING_MAX_LENGTH} characters",
            SCIM_TYPE_INVALID_VALUE,
        )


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
        validate_attribute_lengths(extension, value)
        _validate_attribute_values(extension.attributes, value, prefix="")


def validate_attribute_lengths(schema: ScimSchema, payload: Mapping[str, Any]) -> None:
    """Reject a client-supplied string longer than its persisted column bound.

    A registry attribute carrying ``max_length`` maps to a bounded column (or a
    bounded value), so an over-long value would fail at the database as a
    DataError instead of an RFC 7644 ``400 invalidValue``. Complex attributes
    recurse into their sub-attributes, including every entry of a multi-valued
    attribute.
    """
    _validate_attribute_lengths(schema.attributes, payload, prefix="")


def _validate_attribute_lengths(
    attributes: Sequence[ScimAttribute],
    payload: Mapping[str, Any],
    *,
    prefix: str,
) -> None:
    for attribute in attributes:
        if not attribute.implemented or attribute.mutability == READ_ONLY:
            continue
        path = f"{prefix}{attribute.name}"
        value = find_attribute_value(payload, attribute.name)
        if value is None:
            continue
        if attribute.sub_attributes:
            _validate_complex_lengths(attribute, path, value)
            continue
        _validate_scalar_length(attribute, path, value)


def _validate_complex_lengths(attribute: ScimAttribute, path: str, value: Any) -> None:
    entries = value if isinstance(value, list) else [value]
    for entry in entries:
        if isinstance(entry, Mapping):
            _validate_attribute_lengths(attribute.sub_attributes, entry, prefix=f"{path}.")


def _validate_scalar_length(attribute: ScimAttribute, path: str, value: Any) -> None:
    max_length = attribute.max_length
    if max_length is None or not isinstance(value, str) or len(value) <= max_length:
        return
    raise _validation_error(
        f"Attribute '{path}' exceeds the maximum length of {max_length} characters",
        SCIM_TYPE_INVALID_VALUE,
    )


def _validate_attribute_values(
    attributes: Sequence[ScimAttribute],
    payload: Mapping[str, Any],
    *,
    prefix: str,
) -> None:
    """Type-check the implemented client-supplied attributes present in *payload*.

    Extension attributes travel under their URN as raw extra keys (the request
    model does not declare them), so without this an extension value of the
    wrong type (``department: 123``, ``manager: "x"``) would pass validation and
    be silently dropped while the rest of the request is applied. Read-only and
    unimplemented attributes stay ignored, matching the core resource contract.
    """
    for attribute in attributes:
        if not attribute.implemented or attribute.mutability == READ_ONLY:
            continue
        supplied = find_attribute_value(payload, attribute.name)
        if supplied is None:
            continue
        path = f"{prefix}{attribute.name}"
        if attribute.type == TYPE_COMPLEX:
            if not isinstance(supplied, Mapping):
                raise _validation_error(f"Attribute '{path}' must be an object", SCIM_TYPE_INVALID_VALUE)
            _validate_attribute_values(attribute.sub_attributes, supplied, prefix=f"{path}.")
        elif not isinstance(supplied, str):
            raise _validation_error(f"Attribute '{path}' must be a string", SCIM_TYPE_INVALID_VALUE)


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
    input even where the registry marks it ``required``. Attribute and
    sub-attribute names are matched case-insensitively (RFC 7643 section 2.1),
    and a required sub-attribute of a multi-valued complex attribute
    (``members.value``) is checked on every entry.
    """
    _validate_required_attributes(schema.attributes, payload, prefix="")


def _validate_required_attributes(
    attributes: Sequence[ScimAttribute],
    payload: Mapping[str, Any],
    *,
    prefix: str,
) -> None:
    for attribute in attributes:
        if not _is_client_supplied(attribute):
            continue
        path = f"{prefix}{attribute.name}"
        value = find_attribute_value(payload, attribute.name)
        if attribute.required and _is_blank(value):
            raise _validation_error(f"Attribute '{path}' is required", SCIM_TYPE_INVALID_VALUE)
        _validate_sub_attributes(attribute, value, path)


def _is_client_supplied(attribute: ScimAttribute) -> bool:
    return not attribute.common and attribute.mutability != READ_ONLY


def _validate_sub_attributes(attribute: ScimAttribute, value: Any, path: str) -> None:
    if value is None or not attribute.sub_attributes:
        return
    entries = value if isinstance(value, list) else [value]
    for entry in entries:
        if isinstance(entry, Mapping):
            _validate_required_attributes(attribute.sub_attributes, entry, prefix=f"{path}.")


def find_attribute_value(payload: Mapping[str, Any], name: str) -> Any:
    """Return *name*'s value from *payload*, matching names case-insensitively.

    A request model that keeps undeclared attributes dumps both the canonical
    default field (``None``, ``[]`` or ``{}``) and the client's differently-cased
    extra, so the first populated match wins.
    """
    lowered = name.lower()
    found: Any = None
    for raw_name, raw_value in payload.items():
        if isinstance(raw_name, str) and raw_name.lower() == lowered:
            if raw_value is not None and not (isinstance(raw_value, (list, dict)) and not raw_value):
                return raw_value
            found = raw_value
    return found


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def manager_value_from_ref(value: Any) -> str | None:
    """Derive a manager value from a SCIM ``$ref`` URI (its trailing path segment).

    ``manager.$ref`` is the URI of the manager User resource; the stored manager
    value is the id it addresses. A non-string or URI without a trailing segment
    yields ``None``.
    """
    if not isinstance(value, str):
        return None
    stripped = value.strip().rstrip("/")
    if not stripped:
        return None
    segment = stripped.rsplit("/", 1)[-1].strip()
    return segment or None
