"""SCIM 2.0 PATCH engine: path grammar, value validation and resource application.

RFC 7644 section 3.5.2 defines one grammar for a PATCH operation:

* the verb is case-insensitive ``add``, ``replace`` or ``remove``;
* a path is a top-level attribute, a sub-attribute (``name.givenName``), a
  multi-valued attribute with a value filter (``members[value eq "..."]``), or
  omitted when the operation carries a value object;
* every attribute name, sub-attribute name and value-filter operator is
  case-insensitive, and the attribute metadata comes from
  :mod:`farna.scim.schema` rather than a private per-resource list.

An unknown, read-only or not-implemented path is rejected with the RFC 7644
error envelope (``invalidPath`` or ``mutability``); an invalid value is rejected
with ``invalidValue``. No path is ever silently ignored.

Two values that identity providers echo back are accepted and discarded: the
``display`` of a ``members`` entry, and, in a path-less add or replace, an
``id`` equal to the target resource's own id.

The engine is split in two: :func:`parse_patch_operations` parses and validates
every operation against a schema without touching a resource, and the resource
appliers (:func:`apply_user_patch_operations`,
:func:`apply_group_patch_operations`) perform the validated changes through a
narrow target interface so the grammar stays testable without HTTP or a
database.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from fastapi import HTTPException, status

from farna.api.scim.errors import (
    SCIM_TYPE_INVALID_PATH,
    SCIM_TYPE_INVALID_SYNTAX,
    SCIM_TYPE_INVALID_VALUE,
    SCIM_TYPE_MUTABILITY,
    scim_error_body,
)
from farna.api.scim.validation import find_attribute_value, manager_value_from_ref
from farna.scim.schema import (
    READ_WRITE,
    SCIM_STRING_MAX_LENGTH,
    TYPE_BOOLEAN,
    TYPE_COMPLEX,
    UNASSIGNED_ACTIVE,
    UNASSIGNED_DISPLAY_NAME,
    UNASSIGNED_EMAILS,
    UNASSIGNED_NAME,
    UNASSIGNED_NAME_FAMILY,
    UNASSIGNED_NAME_FORMATTED,
    UNASSIGNED_NAME_GIVEN,
    UNASSIGNED_NAME_MIDDLE,
    ScimAttribute,
    ScimSchema,
    attribute_is_unassigned,
    bound_display_name,
    find_schema_by_urn,
    normalize_unassigned_markers,
    strip_schema_urn_prefix,
)

_LIT_EXTERNAL_ID: Final = "externalId"
SCIM_KEY_FAMILY_NAME: Final = "familyName"
SCIM_KEY_FORMATTED: Final = "formatted"
SCIM_KEY_GIVEN_NAME: Final = "givenName"
_LIT_MEMBERS: Final = "members"
SCIM_KEY_MIDDLE_NAME: Final = "middleName"
SCIM_KEY_PRIMARY: Final = "primary"
_LIT_REMOVE: Final = "remove"
_LIT_SCIM_MANAGER_VALUE: Final = "scim_manager_value"
_LIT_SCIM_UNASSIGNED: Final = "scim_unassigned"

#: RFC 7644 PATCH verbs, matched case-insensitively.
_SUPPORTED_OPS = frozenset({"add", "replace", _LIT_REMOVE})

_PATCH_PATH_MUST_BE_STRINGS = "PATCH attribute paths must be strings"

_PATH_PATTERN = re.compile(
    r"^(?P<attribute>[A-Za-z$][A-Za-z0-9_$-]*)"
    r"(?:\[(?P<filter>[^\]]*)\])?"
    r"(?:\.(?P<sub>[A-Za-z$][A-Za-z0-9_$-]*))?$"
)
_FILTER_PATTERN = re.compile(
    r'^(?P<attribute>[A-Z$][A-Z0-9_$-]*)\s+eq\s+"(?P<value>[^"]*)"$',
    re.IGNORECASE,
)


class PatchOperationLike(Protocol):
    """The operation fields the engine reads from a request model."""

    op: str
    path: str | None
    value: Any


@dataclass(frozen=True, slots=True)
class ValueFilter:
    """A parsed ``[subAttribute eq "value"]`` value filter."""

    attribute: ScimAttribute
    value: str


@dataclass(frozen=True, slots=True)
class PatchPath:
    """A parsed, validated PATCH target path."""

    attribute: ScimAttribute
    sub_attribute: ScimAttribute | None
    value_filter: ValueFilter | None
    raw: str
    extension_urn: str | None = None

    @property
    def target(self) -> ScimAttribute:
        """The attribute whose value the path addresses."""
        return self.sub_attribute if self.sub_attribute is not None else self.attribute


@dataclass(frozen=True, slots=True)
class ParsedOperation:
    """One operation with its path resolved and its value validated."""

    op: str
    path: PatchPath
    value: Any


@dataclass(frozen=True, slots=True)
class UserPatchOutcome:
    """The membership-scoped changes a User PATCH requested."""

    deactivate_requested: bool
    activate_requested: bool
    external_id_changed: bool = False
    external_id: str | None = None
    attributes_changed: bool = False


class UserPatchTarget(Protocol):
    """The User fields the PATCH engine can mutate.

    The transient ``scim_*`` members carry the membership-scoped attribute
    values the route stamped on the account before applying the patch.
    """

    email: str
    display_name: str


#: The enterprise-extension attributes the User PATCH engine persists.
_ENTERPRISE_SCALAR_FIELDS: Mapping[str, str] = {
    "department": "scim_department",
    "division": "scim_division",
    "organization": "scim_organization",
    "employeeNumber": "scim_employee_number",
}

_NAME_SUB_MARKERS: Mapping[str, str] = {
    SCIM_KEY_FORMATTED: UNASSIGNED_NAME_FORMATTED,
    SCIM_KEY_GIVEN_NAME: UNASSIGNED_NAME_GIVEN,
    SCIM_KEY_MIDDLE_NAME: UNASSIGNED_NAME_MIDDLE,
    SCIM_KEY_FAMILY_NAME: UNASSIGNED_NAME_FAMILY,
}


def _normalize_email_entry(entry: Any) -> dict[str, object] | None:
    """Build one normalised email entry, or ``None`` when it has no usable value."""
    if not isinstance(entry, Mapping):
        return None
    raw_value = find_attribute_value(entry, "value")
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    raw_type = find_attribute_value(entry, "type")
    email_type = raw_type if isinstance(raw_type, str) and raw_type.strip() else "work"
    raw_primary = find_attribute_value(entry, SCIM_KEY_PRIMARY)
    primary = raw_primary if isinstance(raw_primary, bool) else False
    return {"value": raw_value, "type": email_type, SCIM_KEY_PRIMARY: primary}


def _enforce_single_primary(normalized: list[dict[str, object]]) -> None:
    """Demote extra primaries, then promote the first entry when none is primary."""
    has_primary = False
    for email in normalized:
        if email[SCIM_KEY_PRIMARY] is not True:
            continue
        if has_primary:
            email[SCIM_KEY_PRIMARY] = False
        has_primary = True
    if normalized and not has_primary:
        normalized[0][SCIM_KEY_PRIMARY] = True


def normalize_emails(entries: Sequence[Mapping[str, Any]] | None) -> list[dict[str, object]]:
    """Normalise a SCIM email list into the persisted ``value``/``type``/``primary`` shape.

    Entries without a non-empty string ``value`` are dropped. ``type`` defaults
    to ``work`` and ``primary`` defaults to false; SCIM allows at most one
    primary email, so any additional ``primary: true`` entry is demoted. When a
    non-empty list carries no primary entry the first entry becomes primary, so
    the resource always has exactly one primary email. An empty result means "no
    stored list" and the serialiser derives the primary work address from the
    account user name.
    """
    normalized = [email for email in (_normalize_email_entry(entry) for entry in entries or ()) if email is not None]
    _enforce_single_primary(normalized)
    return normalized


@dataclass(frozen=True, slots=True)
class GroupPatchTarget:
    """The async mutations a Group PATCH applies through."""

    rename: Callable[[str], Awaitable[None]]
    list_member_ids: Callable[[], Awaitable[list[uuid.UUID]]]
    add_member: Callable[[uuid.UUID], Awaitable[None]]
    remove_member: Callable[[uuid.UUID], Awaitable[None]]
    resolve_members: Callable[[Sequence[str]], Awaitable[list[uuid.UUID]]] | None = None
    set_external_id: Callable[[str | None], Awaitable[None]] | None = None


def _quoted(value: str) -> str:
    return f"'{value}'"


def patch_error(detail: str, scim_type: str) -> HTTPException:
    """Build a 400 SCIM error exception carrying the RFC 7644 keyword."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=scim_error_body(status.HTTP_400_BAD_REQUEST, detail, scim_type),
    )


def _invalid_path(raw_path: str) -> HTTPException:
    return patch_error(f"Invalid attribute path {_quoted(raw_path)}", SCIM_TYPE_INVALID_PATH)


def _invalid_extension_schemas(extension: ScimSchema) -> HTTPException:
    return patch_error(
        f"A PATCH value for {_quoted(extension.urn)} carries an invalid schemas attribute",
        SCIM_TYPE_INVALID_VALUE,
    )


def parse_patch_operations(
    schema: ScimSchema,
    operations: Sequence[PatchOperationLike],
    *,
    extensions: Sequence[ScimSchema] = (),
    resource_id: uuid.UUID | None = None,
) -> list[ParsedOperation]:
    """Parse and validate every operation against *schema* and *extensions*.

    A no-path operation's value object is expanded into one operation per
    attribute key, so the resource applier only ever sees addressed paths. A
    path may carry the schema URN prefix (core or an extension schema) and an
    extension attribute may also be addressed bare by name. *resource_id* is the
    target resource's id: a no-path add or replace may echo it, and it is
    dropped; any other ``id`` value is refused as ``mutability``.
    """
    if not operations:
        raise patch_error("A PatchOp request requires at least one operation", SCIM_TYPE_INVALID_VALUE)
    parsed: list[ParsedOperation] = []
    for operation in operations:
        verb = _parse_verb(operation.op)
        if operation.path is None:
            parsed.extend(_parse_no_path_operation(schema, verb, operation.value, extensions, resource_id))
            continue
        extension_operations = _parse_extension_root_operations(schema, verb, operation.path, operation.value, extensions)
        if extension_operations is not None:
            parsed.extend(extension_operations)
            continue
        path = _parse_path(schema, operation.path, extensions)
        value = _validate_operation_value(path, verb, operation.value)
        parsed.append(ParsedOperation(op=verb, path=path, value=value))
    return parsed


def _extension_root_schema(schema: ScimSchema, extensions: Sequence[ScimSchema], raw_path: str) -> ScimSchema | None:
    candidate = find_schema_by_urn((schema, *extensions), raw_path.strip())
    if candidate is None or not candidate.extension or candidate.schema_extension_for != schema.resource_type:
        return None
    return candidate


def _parse_extension_root_operations(
    schema: ScimSchema,
    verb: str,
    raw_path: str,
    raw_value: Any,
    extensions: Sequence[ScimSchema],
) -> list[ParsedOperation] | None:
    extension = _extension_root_schema(schema, extensions, raw_path)
    if extension is None:
        return None
    if verb == _LIT_REMOVE:
        if raw_value is not None:
            raise patch_error(f"Removing {_quoted(raw_path)} must not carry a value", SCIM_TYPE_INVALID_VALUE)
        return [
            ParsedOperation(
                op=_LIT_REMOVE,
                path=_parse_path(schema, f"{extension.urn}:{attribute.name}", extensions),
                value=None,
            )
            for attribute in extension.attributes
            if attribute.implemented
        ]
    if not isinstance(raw_value, Mapping):
        raise patch_error(f"A {verb} operation for {_quoted(raw_path)} requires an object value", SCIM_TYPE_INVALID_VALUE)
    if verb == "add" and not raw_value:
        raise patch_error(f"A {verb} operation for {_quoted(raw_path)} requires an extension attribute", SCIM_TYPE_INVALID_VALUE)
    operations: list[ParsedOperation] = []
    if verb == "replace":
        operations.extend(
            ParsedOperation(
                op=_LIT_REMOVE,
                path=_parse_path(schema, f"{extension.urn}:{attribute.name}", extensions),
                value=None,
            )
            for attribute in extension.attributes
            if attribute.implemented
        )
    for raw_name, attribute_value in raw_value.items():
        if not isinstance(raw_name, str):
            raise patch_error(_PATCH_PATH_MUST_BE_STRINGS, SCIM_TYPE_INVALID_VALUE)
        if raw_name.lower() == "schemas":
            _validate_extension_root_schemas(extension, attribute_value)
            continue
        path = _parse_path(schema, f"{extension.urn}:{raw_name}", extensions)
        operations.append(ParsedOperation(op=verb, path=path, value=_validate_operation_value(path, verb, attribute_value)))
    if verb == "add" and not operations:
        raise patch_error(f"A {verb} operation for {_quoted(raw_path)} requires an extension attribute", SCIM_TYPE_INVALID_VALUE)
    return operations


def _validate_extension_root_schemas(extension: ScimSchema, raw_value: Any) -> None:
    if not isinstance(raw_value, Sequence) or isinstance(raw_value, (str, bytes, bytearray)) or not raw_value:
        raise _invalid_extension_schemas(extension)
    entries: list[str] = []
    for entry in raw_value:
        if not isinstance(entry, str):
            raise _invalid_extension_schemas(extension)
        entries.append(entry.lower())
    if extension.urn.lower() not in entries:
        raise _invalid_extension_schemas(extension)


@dataclass(slots=True)
class _UserPatchState:
    """Mutable accumulator for one User PATCH application."""

    deactivate_requested: bool = False
    activate_requested: bool = False
    external_id_changed: bool = False
    external_id: str | None = None
    attributes_changed: bool = False


def apply_user_patch_operations(
    account: UserPatchTarget,
    schema: ScimSchema,
    operations: Sequence[PatchOperationLike],
    *,
    extensions: Sequence[ScimSchema] = (),
    resource_id: uuid.UUID | None = None,
) -> UserPatchOutcome:
    """Apply validated User PATCH operations to *account*.

    Returns the membership-scoped active requests; the caller routes them
    through the last-admin guard and ``deactivate_break_glass``. The SCIM User
    attributes (displayName, the name sub-attributes, multi-valued emails and
    the enterprise extension) are mutated on the account's transient
    ``scim_*`` members and persisted by the route.
    """
    state = _UserPatchState()
    for operation in parse_patch_operations(schema, operations, extensions=extensions, resource_id=resource_id):
        _apply_user_operation(account, state, operation)
    return UserPatchOutcome(
        deactivate_requested=state.deactivate_requested,
        activate_requested=state.activate_requested,
        external_id_changed=state.external_id_changed,
        external_id=state.external_id,
        attributes_changed=state.attributes_changed,
    )


def _apply_user_operation(account: UserPatchTarget, state: _UserPatchState, operation: ParsedOperation) -> None:
    attribute_name = operation.path.attribute.name
    if attribute_name == "userName":
        account.email = str(operation.value)
    elif attribute_name == "active":
        _apply_active_operation(account, state, operation)
    elif attribute_name == "displayName":
        _apply_display_name(account, operation)
        state.attributes_changed = True
    elif attribute_name == "name":
        _apply_name(account, operation)
        state.attributes_changed = True
    elif attribute_name == "emails":
        _apply_emails(account, operation)
        state.attributes_changed = True
    elif attribute_name == _LIT_EXTERNAL_ID:
        _apply_external_id_operation(state, operation)
    elif attribute_name in _ENTERPRISE_SCALAR_FIELDS:
        _apply_enterprise_scalar(account, operation, _ENTERPRISE_SCALAR_FIELDS[attribute_name])
        state.attributes_changed = True
    elif attribute_name == "manager":
        _apply_manager(account, operation)
        state.attributes_changed = True
    else:
        raise patch_error(
            f"Attribute '{operation.path.raw}' is not supported by the User PATCH engine",
            SCIM_TYPE_INVALID_PATH,
        )


def _apply_active_operation(target: Any, state: _UserPatchState, operation: ParsedOperation) -> None:
    if operation.op == _LIT_REMOVE:
        _mark_unassigned(target, UNASSIGNED_ACTIVE)
        state.attributes_changed = True
        return
    if _clear_unassigned(target, UNASSIGNED_ACTIVE):
        state.attributes_changed = True
    if operation.value:
        state.activate_requested = True
    else:
        state.deactivate_requested = True


def _apply_external_id_operation(state: _UserPatchState, operation: ParsedOperation) -> None:
    state.external_id_changed = True
    state.external_id = None if operation.op == _LIT_REMOVE else str(operation.value)


async def apply_group_patch_operations(
    target: GroupPatchTarget,
    schema: ScimSchema,
    operations: Sequence[PatchOperationLike],
    *,
    resource_id: uuid.UUID | None = None,
) -> None:
    """Apply validated Group PATCH operations through *target*."""
    for operation in parse_patch_operations(schema, operations, resource_id=resource_id):
        attribute_name = operation.path.attribute.name
        if attribute_name == "displayName":
            await target.rename(str(operation.value))
        elif attribute_name == _LIT_MEMBERS:
            await _apply_group_members(target, operation)
        elif attribute_name == _LIT_EXTERNAL_ID:
            await _apply_group_external_id(target, operation)
        else:
            raise patch_error(
                f"Attribute '{operation.path.raw}' is not supported by the Group PATCH engine",
                SCIM_TYPE_INVALID_PATH,
            )


async def _apply_group_external_id(target: GroupPatchTarget, operation: ParsedOperation) -> None:
    if target.set_external_id is None:
        raise patch_error(
            "Attribute 'externalId' is not supported by the Group PATCH engine",
            SCIM_TYPE_INVALID_PATH,
        )
    await target.set_external_id(None if operation.op == _LIT_REMOVE else str(operation.value))


def parse_member_uuid(value: Any) -> uuid.UUID | None:
    """Parse a SCIM member ``value`` as a UUID, or None when it is not one."""
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


# ── Path grammar ─────────────────────────────────────────────────────


def _parse_verb(raw: str) -> str:
    verb = raw.strip().lower()
    if verb not in _SUPPORTED_OPS:
        raise patch_error(
            f"Unsupported PATCH operation '{raw}'. Supported: add, remove, replace",
            SCIM_TYPE_INVALID_SYNTAX,
        )
    return verb


def _parse_no_path_operation(
    schema: ScimSchema,
    verb: str,
    value: Any,
    extensions: Sequence[ScimSchema],
    resource_id: uuid.UUID | None,
) -> list[ParsedOperation]:
    if not isinstance(value, Mapping):
        raise patch_error("A PATCH operation without a path requires a value object", SCIM_TYPE_INVALID_VALUE)
    if not value:
        raise patch_error("A PATCH value object must not be empty", SCIM_TYPE_INVALID_VALUE)
    parsed: list[ParsedOperation] = []
    for raw_path, raw_value in value.items():
        if not isinstance(raw_path, str):
            raise patch_error(_PATCH_PATH_MUST_BE_STRINGS, SCIM_TYPE_INVALID_VALUE)
        nested = _nested_schema_for_urn(schema, extensions, raw_path)
        if nested is not None:
            parsed.extend(_expand_nested_schema_object(schema, extensions, verb, nested, raw_value, resource_id))
            continue
        if _is_echoed_resource_id(schema, verb, raw_path, raw_value, resource_id):
            continue
        path = _parse_path(schema, raw_path, extensions)
        parsed.append(ParsedOperation(op=verb, path=path, value=_validate_operation_value(path, verb, raw_value)))
    return parsed


def _expand_nested_schema_object(
    schema: ScimSchema,
    extensions: Sequence[ScimSchema],
    verb: str,
    nested_schema: ScimSchema,
    raw_value: Any,
    resource_id: uuid.UUID | None,
) -> list[ParsedOperation]:
    """Expand a value object keyed by a schema URN (core or extension)."""
    if not isinstance(raw_value, Mapping):
        raise patch_error(
            f"A PATCH value for '{nested_schema.urn}' requires an object value",
            SCIM_TYPE_INVALID_VALUE,
        )
    parsed: list[ParsedOperation] = []
    for attribute_name, attribute_value in raw_value.items():
        if not isinstance(attribute_name, str):
            raise patch_error(_PATCH_PATH_MUST_BE_STRINGS, SCIM_TYPE_INVALID_VALUE)
        qualified = f"{nested_schema.urn}:{attribute_name}"
        if _is_echoed_resource_id(schema, verb, qualified, attribute_value, resource_id):
            continue
        path = _parse_path(schema, qualified, extensions)
        parsed.append(ParsedOperation(op=verb, path=path, value=_validate_operation_value(path, verb, attribute_value)))
    return parsed


def _is_echoed_resource_id(
    schema: ScimSchema,
    verb: str,
    raw_key: str,
    raw_value: Any,
    resource_id: uuid.UUID | None,
) -> bool:
    if verb == _LIT_REMOVE or resource_id is None:
        return False
    stripped = strip_schema_urn_prefix((schema,), raw_key)
    name = raw_key.strip() if stripped is None else stripped[1]
    return name.lower() == "id" and raw_value == str(resource_id)


def _nested_schema_for_urn(schema: ScimSchema, extensions: Sequence[ScimSchema], raw_path: str) -> ScimSchema | None:
    return find_schema_by_urn((schema, *extensions), raw_path)


def _strip_schema_urn(schema: ScimSchema, extensions: Sequence[ScimSchema], raw_path: str) -> tuple[str, ScimSchema | None, str | None]:
    """Strip a leading schema URN prefix; return (remainder, owning extension, extension_urn)."""
    stripped = strip_schema_urn_prefix((schema, *extensions), raw_path)
    if stripped is None:
        return raw_path.strip(), None, None
    candidate, remainder = stripped
    extension_urn = candidate.urn if candidate.extension else None
    return remainder, candidate, extension_urn


def _resolve_attribute(
    schema: ScimSchema,
    extensions: Sequence[ScimSchema],
    prefix_schema: ScimSchema | None,
    name: str,
    raw_path: str,
) -> tuple[ScimAttribute, str | None]:
    candidates = (prefix_schema,) if prefix_schema is not None else (schema, *extensions)
    for candidate in candidates:
        try:
            attribute = candidate.find(name)
        except KeyError:
            continue
        if not attribute.implemented:
            raise _invalid_path(raw_path)
        extension_urn = candidate.urn if candidate.extension else None
        return attribute, extension_urn
    raise _invalid_path(raw_path)


def _find_implemented_sub_attribute(attribute: ScimAttribute, name: str, raw_path: str) -> ScimAttribute:
    try:
        sub_attribute = attribute.find_sub_attribute(name)
    except KeyError:
        raise _invalid_path(raw_path) from None
    if not sub_attribute.implemented:
        raise _invalid_path(raw_path)
    return sub_attribute


def _require_writable(attribute: ScimAttribute, raw_path: str) -> None:
    if attribute.mutability != READ_WRITE:
        raise patch_error(
            f"Attribute {_quoted(raw_path)} is {attribute.mutability} and cannot be modified",
            SCIM_TYPE_MUTABILITY,
        )


def _parse_path_filter(attribute: ScimAttribute, filter_text: str | None, raw_path: str) -> ValueFilter | None:
    if filter_text is None:
        return None
    if not attribute.multi_valued:
        raise patch_error(f"Path {_quoted(raw_path)} applies a value filter to a single-valued attribute", SCIM_TYPE_INVALID_PATH)
    return _parse_value_filter(attribute, filter_text, raw_path)


def _parse_path_sub_attribute(attribute: ScimAttribute, sub_name: str | None, raw_path: str) -> ScimAttribute | None:
    if sub_name is None:
        return None
    if attribute.multi_valued:
        raise patch_error(
            f"Path {_quoted(raw_path)} targets a sub-attribute of a multi-valued attribute",
            SCIM_TYPE_INVALID_PATH,
        )
    sub_attribute = _find_implemented_sub_attribute(attribute, sub_name, raw_path)
    _require_writable(sub_attribute, raw_path)
    return sub_attribute


def _parse_path(schema: ScimSchema, raw_path: str, extensions: Sequence[ScimSchema] = ()) -> PatchPath:
    normalized, prefix_schema, prefix_extension_urn = _strip_schema_urn(schema, extensions, raw_path)
    match = _PATH_PATTERN.fullmatch(normalized)
    if match is None:
        raise _invalid_path(raw_path)
    attribute, extension_urn = _resolve_attribute(schema, extensions, prefix_schema, match.group("attribute"), raw_path)
    _require_writable(attribute, raw_path)
    value_filter = _parse_path_filter(attribute, match.group("filter"), raw_path)
    sub_attribute = _parse_path_sub_attribute(attribute, match.group("sub"), raw_path)
    return PatchPath(
        attribute=attribute,
        sub_attribute=sub_attribute,
        value_filter=value_filter,
        raw=normalized,
        extension_urn=prefix_extension_urn or extension_urn,
    )


def _parse_value_filter(attribute: ScimAttribute, filter_text: str, raw_path: str) -> ValueFilter:
    match = _FILTER_PATTERN.fullmatch(filter_text.strip())
    if match is None:
        raise patch_error(f"Invalid value filter in path {_quoted(raw_path)}", SCIM_TYPE_INVALID_PATH)
    filter_attribute = _find_implemented_sub_attribute(attribute, match.group("attribute"), raw_path)
    return ValueFilter(attribute=filter_attribute, value=match.group("value"))


# ── Value validation ─────────────────────────────────────────────────


def _validate_operation_value(path: PatchPath, verb: str, raw_value: Any) -> Any:
    if verb == _LIT_REMOVE:
        return _validate_remove_value(path, raw_value)
    if path.value_filter is not None:
        raise patch_error(
            f"Path {_quoted(path.raw)} selects a value filter, which only supports remove",
            SCIM_TYPE_INVALID_PATH,
        )
    if raw_value is None:
        raise patch_error(f"A {verb} operation for {_quoted(path.raw)} requires a value", SCIM_TYPE_INVALID_VALUE)
    return _coerce_path_target_value(path.target, raw_value, path.raw)


def _validate_remove_value(path: PatchPath, raw_value: Any) -> Any:
    if path.value_filter is not None:
        if raw_value is not None:
            raise patch_error(f"Removing {_quoted(path.raw)} must not carry a value", SCIM_TYPE_INVALID_VALUE)
        return None
    if path.attribute.name == _LIT_MEMBERS and path.sub_attribute is None:
        if raw_value is None:
            return None
        return _coerce_multi_complex(path.attribute, raw_value, path.raw)
    if raw_value is not None:
        raise patch_error(f"Removing {_quoted(path.raw)} must not carry a value", SCIM_TYPE_INVALID_VALUE)
    if path.target.required:
        raise patch_error(f"Attribute {_quoted(path.raw)} is required and cannot be removed", SCIM_TYPE_MUTABILITY)
    return None


def _coerce_path_target_value(attribute: ScimAttribute, value: Any, field: str) -> Any:
    if not attribute.implemented:
        raise patch_error(f"Invalid attribute path {_quoted(field)}", SCIM_TYPE_INVALID_PATH)
    if attribute.mutability != READ_WRITE:
        raise patch_error(f"Attribute {_quoted(field)} is {attribute.mutability} and cannot be modified", SCIM_TYPE_MUTABILITY)
    if attribute.type == TYPE_COMPLEX:
        if attribute.multi_valued:
            return _coerce_multi_complex(attribute, value, field)
        return _coerce_complex(attribute, value, field)
    return _coerce_scalar(attribute, value, field)


def _coerce_complex(attribute: ScimAttribute, value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise patch_error(f"Attribute {_quoted(field)} requires an object value", SCIM_TYPE_INVALID_VALUE)
    coerced: dict[str, Any] = {}
    for raw_name, raw_value in value.items():
        if not isinstance(raw_name, str):
            raise patch_error(f"Attribute {_quoted(field)} requires string sub-attribute names", SCIM_TYPE_INVALID_VALUE)
        sub_path = f"{field}.{raw_name}"
        try:
            sub_attribute = attribute.find_sub_attribute(raw_name)
        except KeyError:
            raise patch_error(f"Invalid attribute path '{sub_path}'", SCIM_TYPE_INVALID_PATH) from None
        if attribute.name == _LIT_MEMBERS and sub_attribute.name == "display":
            continue
        coerced[sub_attribute.name] = _coerce_path_target_value(sub_attribute, raw_value, sub_path)
    for sub_attribute in attribute.sub_attributes:
        if sub_attribute.required and sub_attribute.implemented and sub_attribute.name not in coerced:
            raise patch_error(f"Attribute '{attribute.name}.{sub_attribute.name}' is required", SCIM_TYPE_INVALID_VALUE)
    return coerced


def _coerce_multi_complex(attribute: ScimAttribute, value: Any, field: str) -> list[dict[str, Any]]:
    items: list[Any]
    if isinstance(value, Mapping):
        items = [value]
    elif isinstance(value, list):
        items = list(value)
    else:
        raise patch_error(
            f"Attribute {_quoted(field)} requires an object or an array of objects",
            SCIM_TYPE_INVALID_VALUE,
        )
    return [_coerce_complex(attribute, item, field) for item in items]


def _check_scalar_length(attribute: ScimAttribute, value: str, field: str) -> None:
    if attribute.max_length is not None and len(value) > attribute.max_length:
        raise patch_error(
            f"Attribute {_quoted(field)} exceeds the maximum length of {attribute.max_length} characters",
            SCIM_TYPE_INVALID_VALUE,
        )


def _coerce_scalar(attribute: ScimAttribute, value: Any, field: str) -> str | bool:
    if attribute.type == TYPE_BOOLEAN:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered == "true":
                return True
            if lowered == "false":
                return False
        raise patch_error(f"Attribute {_quoted(field)} requires a boolean value", SCIM_TYPE_INVALID_VALUE)
    if not isinstance(value, str):
        raise patch_error(f"Attribute {_quoted(field)} requires a string value", SCIM_TYPE_INVALID_VALUE)
    if attribute.required and not value:
        raise patch_error(f"Attribute {_quoted(field)} is required", SCIM_TYPE_INVALID_VALUE)
    _check_scalar_length(attribute, value, field)
    return value


# ── User attribute application ───────────────────────────────────────


def _target_str(target: Any, name: str) -> str | None:
    value = getattr(target, name, None)
    return value if isinstance(value, str) else None


def _unassigned_markers(target: Any) -> set[str]:
    return set(normalize_unassigned_markers(getattr(target, _LIT_SCIM_UNASSIGNED, None)))


def _write_unassigned_markers(target: Any, markers: set[str]) -> None:
    normalized = normalize_unassigned_markers(markers)
    _set_transient(target, _LIT_SCIM_UNASSIGNED, normalized or None)


def _mark_unassigned(target: Any, name: str) -> None:
    markers = _unassigned_markers(target)
    markers.add(name)
    _write_unassigned_markers(target, markers)


def _clear_unassigned(target: Any, *names: str) -> bool:
    markers = _unassigned_markers(target)
    updated = markers - set(names)
    if updated == markers:
        return False
    _write_unassigned_markers(target, updated)
    return True


def _apply_display_name(target: Any, operation: ParsedOperation) -> None:
    if operation.op == _LIT_REMOVE:
        target.scim_display_name = None
        _mark_unassigned(target, UNASSIGNED_DISPLAY_NAME)
        return
    _clear_unassigned(target, UNASSIGNED_DISPLAY_NAME)
    value = str(operation.value)
    target.scim_display_name = value
    target.display_name = value


def _split_name(display_name: str | None) -> tuple[str, str]:
    if not display_name:
        return "", ""
    parts = display_name.split(" ")
    return parts[0], " ".join(parts[1:])


def _join_name(given: str, family: str) -> str:
    if given and family:
        return f"{given} {family}"
    return given or family


def _checked_joined_display_name(given: str, family: str, field: str) -> str:
    """Reject a client-supplied given/family combination that exceeds the column."""
    joined = _join_name(given, family)
    if len(joined) > SCIM_STRING_MAX_LENGTH:
        raise patch_error(
            f"Attribute {_quoted(field)} combined givenName and familyName exceeds the maximum length of {SCIM_STRING_MAX_LENGTH} characters",
            SCIM_TYPE_INVALID_VALUE,
        )
    return joined


def _read_name_state(target: Any) -> tuple[str, str | None, str, str | None]:
    """Read the stored name parts, falling back to the account display name.

    When the membership has no stored SCIM name field yet, the account display
    name is split on spaces (the legacy projection) so an existing account keeps
    a sensible given/family projection. An explicitly unassigned ``name`` starts
    empty instead of re-deriving from the account.
    """
    if attribute_is_unassigned(getattr(target, _LIT_SCIM_UNASSIGNED, None), UNASSIGNED_NAME):
        return "", None, "", None
    given = _target_str(target, "scim_name_given")
    middle = _target_str(target, "scim_name_middle")
    family = _target_str(target, "scim_name_family")
    formatted = _target_str(target, "scim_name_formatted")
    if any(value is not None for value in (given, middle, family, formatted)):
        return given or "", middle, family or "", formatted
    fallback_given, fallback_family = _split_name(getattr(target, "display_name", None))
    return fallback_given, None, fallback_family, None


def _set_transient(target: Any, attribute: str, value: Any) -> None:
    setattr(target, attribute, value)


def _write_name_state(target: Any, given: str, middle: str | None, family: str, formatted: str | None) -> None:
    _set_transient(target, "scim_name_given", given or None)
    _set_transient(target, "scim_name_middle", middle or None)
    _set_transient(target, "scim_name_family", family or None)
    _set_transient(target, "scim_name_formatted", formatted or None)


def _apply_name(target: Any, operation: ParsedOperation) -> None:
    sub_attribute = operation.path.sub_attribute
    if sub_attribute is not None:
        _apply_name_sub_attribute(target, operation, sub_attribute.name)
    else:
        _apply_name_object(target, operation)


def _apply_name_sub_attribute(target: Any, operation: ParsedOperation, name: str) -> None:
    given, middle, family, formatted = _read_name_state(target)
    marker = _NAME_SUB_MARKERS[name]
    if operation.op == _LIT_REMOVE or operation.value == "":
        given, middle, family, formatted = _remove_name_sub_attribute(name, given, middle, family)
        _write_name_state(target, given, middle, family, formatted)
        _mark_unassigned(target, marker)
        if not any((given, middle, family, formatted)):
            _mark_unassigned(target, UNASSIGNED_NAME)
        return
    given, middle, family, formatted, formatted_changed = _set_name_sub_attribute(
        name,
        str(operation.value),
        given,
        middle,
        family,
    )
    if formatted_changed and formatted is not None:
        display_name = bound_display_name(formatted)
    elif name in (SCIM_KEY_GIVEN_NAME, SCIM_KEY_FAMILY_NAME):
        display_name = _checked_joined_display_name(given, family, operation.path.raw)
    else:
        display_name = bound_display_name(_join_name(given, family))
    _write_name_state(target, given, middle, family, formatted)
    _clear_unassigned(target, UNASSIGNED_NAME, marker)
    target.display_name = display_name


def _remove_name_sub_attribute(
    name: str,
    given: str,
    middle: str | None,
    family: str,
) -> tuple[str, str | None, str, str | None]:
    if name == SCIM_KEY_GIVEN_NAME:
        return "", middle, family, None
    if name == SCIM_KEY_MIDDLE_NAME:
        return given, None, family, None
    if name == SCIM_KEY_FAMILY_NAME:
        return given, middle, "", None
    return given, middle, family, None


def _set_name_sub_attribute(
    name: str,
    value: str,
    given: str,
    middle: str | None,
    family: str,
) -> tuple[str, str | None, str, str | None, bool]:
    if name == SCIM_KEY_GIVEN_NAME:
        return value, middle, family, None, False
    if name == SCIM_KEY_MIDDLE_NAME:
        return given, value, family, None, False
    if name == SCIM_KEY_FAMILY_NAME:
        return given, middle, value, None, False
    return given, middle, family, value, True


def _unassign_name(target: Any) -> None:
    _clear_unassigned(target, UNASSIGNED_NAME, *_NAME_SUB_MARKERS.values())
    _write_name_state(target, "", None, "", None)
    _mark_unassigned(target, UNASSIGNED_NAME)


def _name_object_values(value: Mapping[str, Any]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key in (SCIM_KEY_GIVEN_NAME, SCIM_KEY_MIDDLE_NAME, SCIM_KEY_FAMILY_NAME, SCIM_KEY_FORMATTED):
        if key in value:
            values[key] = str(value[key])
    return values


def _store_name_object(
    target: Any,
    operation: ParsedOperation,
    supplied: Mapping[str, str],
    given: str,
    middle: str | None,
    family: str,
    formatted_text: str | None,
) -> None:
    supplied_name_part = SCIM_KEY_GIVEN_NAME in supplied or SCIM_KEY_FAMILY_NAME in supplied
    joined = _checked_joined_display_name(given, family, operation.path.raw) if supplied_name_part else bound_display_name(_join_name(given, family))
    if formatted_text is not None:
        target.display_name = bound_display_name(formatted_text)
        formatted = formatted_text
    else:
        formatted = None
        target.display_name = joined
    _write_name_state(target, given, middle, family, formatted)
    if operation.op == "add":
        markers_to_clear = [marker for name, marker in _NAME_SUB_MARKERS.items() if name in supplied]
        _clear_unassigned(target, UNASSIGNED_NAME, *markers_to_clear)
    else:
        _clear_unassigned(target, UNASSIGNED_NAME, *_NAME_SUB_MARKERS.values())


def _apply_name_object(target: Any, operation: ParsedOperation) -> None:
    given, middle, family, formatted = _read_name_state(target)
    if operation.op == _LIT_REMOVE:
        _unassign_name(target)
        return
    value = operation.value
    if operation.op == "add" and not value:
        return
    if operation.op != "add":
        given, middle, family, formatted = "", None, "", None
    supplied = _name_object_values(value)
    given = supplied.get(SCIM_KEY_GIVEN_NAME, given)
    middle = supplied.get(SCIM_KEY_MIDDLE_NAME, middle)
    family = supplied.get(SCIM_KEY_FAMILY_NAME, family)
    formatted_text = supplied.get(SCIM_KEY_FORMATTED)
    if formatted_text is not None:
        formatted = formatted_text
    if operation.op != "add" and not any((given, middle, family, formatted)):
        _unassign_name(target)
        return
    _store_name_object(target, operation, supplied, given, middle, family, formatted_text)


def _stored_email_entries(target: Any) -> list[dict[str, object]]:
    raw = getattr(target, "scim_emails", None)
    if not isinstance(raw, list):
        return []
    return normalize_emails([entry for entry in raw if isinstance(entry, Mapping)])


def _current_emails(target: Any) -> list[dict[str, object]]:
    if attribute_is_unassigned(getattr(target, _LIT_SCIM_UNASSIGNED, None), UNASSIGNED_EMAILS):
        return []
    stored = _stored_email_entries(target)
    if stored:
        return stored
    email = _target_str(target, "email")
    if not email:
        return []
    return [{"value": email, "type": "work", SCIM_KEY_PRIMARY: True}]


def _apply_emails_filter(target: Any, value_filter: ValueFilter) -> None:
    remaining = [entry for entry in _current_emails(target) if not _entry_matches_filter(value_filter, entry)]
    normalized = normalize_emails(remaining)
    target.scim_emails = normalized or None
    if normalized:
        _clear_unassigned(target, UNASSIGNED_EMAILS)
    else:
        _mark_unassigned(target, UNASSIGNED_EMAILS)


def _merge_email_entries(
    current: list[dict[str, object]],
    incoming: list[dict[str, object]],
) -> list[dict[str, object]]:
    seen = {str(entry["value"]).lower() for entry in current}
    merged = list(current)
    for entry in incoming:
        key = str(entry["value"]).lower()
        if key not in seen:
            merged.append(entry)
            seen.add(key)
    return merged


def _apply_emails(target: Any, operation: ParsedOperation) -> None:
    value_filter = operation.path.value_filter
    if value_filter is not None:
        _apply_emails_filter(target, value_filter)
        return
    if operation.op == _LIT_REMOVE:
        target.scim_emails = None
        _mark_unassigned(target, UNASSIGNED_EMAILS)
        return
    incoming = normalize_emails(operation.value)
    if operation.op == "add":
        if incoming:
            merged = _merge_email_entries(_stored_email_entries(target), incoming)
            target.scim_emails = normalize_emails(merged) or None
            _clear_unassigned(target, UNASSIGNED_EMAILS)
        return
    if not incoming:
        target.scim_emails = None
        _mark_unassigned(target, UNASSIGNED_EMAILS)
        return
    target.scim_emails = incoming
    _clear_unassigned(target, UNASSIGNED_EMAILS)


def _apply_enterprise_scalar(target: Any, operation: ParsedOperation, field: str) -> None:
    if operation.op == _LIT_REMOVE:
        setattr(target, field, None)
        return
    setattr(target, field, str(operation.value))


def _apply_manager(target: Any, operation: ParsedOperation) -> None:
    if operation.op == _LIT_REMOVE:
        _set_transient(target, _LIT_SCIM_MANAGER_VALUE, None)
        return
    sub_attribute = operation.path.sub_attribute
    if sub_attribute is not None:
        if sub_attribute.name == "$ref":
            manager_value = manager_value_from_ref(operation.value)
            if manager_value is None:
                raise patch_error("Attribute 'manager.$ref' requires a User resource URI", SCIM_TYPE_INVALID_VALUE)
            _set_transient(target, _LIT_SCIM_MANAGER_VALUE, manager_value)
            return
        value = str(operation.value)
        _set_transient(target, _LIT_SCIM_MANAGER_VALUE, value or None)
        return
    value = operation.value
    if value.get("value"):
        _set_transient(target, _LIT_SCIM_MANAGER_VALUE, str(value["value"]))
        return
    if "$ref" in value:
        manager_value = manager_value_from_ref(value["$ref"])
        if manager_value is None:
            raise patch_error("Attribute 'manager.$ref' requires a User resource URI", SCIM_TYPE_INVALID_VALUE)
        _set_transient(target, _LIT_SCIM_MANAGER_VALUE, manager_value)
        return
    raise patch_error("Attribute 'manager' requires a value", SCIM_TYPE_INVALID_VALUE)


# ── Group members ────────────────────────────────────────────────────


async def _apply_group_members(target: GroupPatchTarget, operation: ParsedOperation) -> None:
    value_filter = operation.path.value_filter
    if value_filter is not None:
        await _remove_filtered_group_members(target, value_filter)
        return
    if operation.op == _LIT_REMOVE:
        await _remove_group_members(target, operation.value)
        return
    desired = await _resolve_target_members(target, _member_values(operation.value))
    if operation.op == "add":
        await _add_group_members(target, desired)
        return
    await _replace_group_members(target, desired)


async def _remove_filtered_group_members(target: GroupPatchTarget, value_filter: ValueFilter) -> None:
    if value_filter.attribute.name == "value" and parse_member_uuid(value_filter.value) is None:
        raise patch_error(f"Invalid member value '{value_filter.value}'", SCIM_TYPE_INVALID_VALUE)
    for member_id in await target.list_member_ids():
        entry = {"value": str(member_id), "type": "User"}
        if _entry_matches_filter(value_filter, entry):
            await target.remove_member(member_id)


async def _remove_group_members(target: GroupPatchTarget, value: Any) -> None:
    if value is None:
        member_ids = await target.list_member_ids()
    else:
        member_ids = _member_ids(value)
    for member_id in member_ids:
        await target.remove_member(member_id)


async def _resolve_target_members(target: GroupPatchTarget, raw_values: Sequence[str]) -> list[uuid.UUID]:
    """Resolve requested member values through the caller's strict resolver.

    The route supplies ``resolve_members`` so PATCH add/replace share the exact
    org-scoped validation that create and full replace use, and a mixed
    valid/invalid request is refused before any member is mutated. Engine-level
    callers without a resolver fall back to UUID parsing only.
    """
    if target.resolve_members is not None:
        return await target.resolve_members(raw_values)
    return _member_ids([{"value": raw_value} for raw_value in raw_values])


async def _add_group_members(target: GroupPatchTarget, member_ids: Sequence[uuid.UUID]) -> None:
    for member_id in member_ids:
        await target.add_member(member_id)


async def _replace_group_members(target: GroupPatchTarget, desired: list[uuid.UUID]) -> None:
    current_ids = await target.list_member_ids()
    desired_set = set(desired)
    current_set = set(current_ids)
    for member_id in current_ids:
        if member_id not in desired_set:
            await target.remove_member(member_id)
    for member_id in desired:
        if member_id not in current_set:
            await target.add_member(member_id)


def _entry_matches_filter(value_filter: ValueFilter, entry: Mapping[str, Any]) -> bool:
    key = value_filter.attribute.name.lower()
    actual = next((value for name, value in entry.items() if name.lower() == key), None)
    if actual is None:
        return False
    return str(actual).lower() == value_filter.value.lower()


def _member_values(values: Sequence[Mapping[str, Any]]) -> list[str]:
    """Validate member UUID syntax and return first-seen raw values (deduped)."""
    raw_values: list[str] = []
    seen: set[uuid.UUID] = set()
    for member in values:
        raw = member["value"]
        parsed = parse_member_uuid(raw)
        if parsed is None:
            raise patch_error(f"Invalid member value '{raw}'", SCIM_TYPE_INVALID_VALUE)
        if parsed not in seen:
            seen.add(parsed)
            raw_values.append(str(raw))
    return raw_values


def _member_ids(values: Sequence[Mapping[str, Any]]) -> list[uuid.UUID]:
    member_ids: list[uuid.UUID] = []
    for member in values:
        parsed = parse_member_uuid(member["value"])
        if parsed is None:
            raise patch_error(f"Invalid member value '{member['value']}'", SCIM_TYPE_INVALID_VALUE)
        member_ids.append(parsed)
    return list(dict.fromkeys(member_ids))
