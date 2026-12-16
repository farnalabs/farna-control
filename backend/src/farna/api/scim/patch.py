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
from typing import Any, Protocol

from fastapi import HTTPException, status

from farna.api.scim.errors import (
    SCIM_TYPE_INVALID_PATH,
    SCIM_TYPE_INVALID_SYNTAX,
    SCIM_TYPE_INVALID_VALUE,
    SCIM_TYPE_MUTABILITY,
    scim_error_body,
)
from farna.scim.schema import (
    EXTERNAL_ID_MAX_LENGTH,
    READ_WRITE,
    TYPE_BOOLEAN,
    TYPE_COMPLEX,
    ScimAttribute,
    ScimSchema,
)

#: RFC 7644 PATCH verbs, matched case-insensitively.
_SUPPORTED_OPS = frozenset({"add", "replace", "remove"})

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


class UserPatchTarget(Protocol):
    """The User fields the PATCH engine can mutate."""

    email: str
    display_name: str


@dataclass(frozen=True, slots=True)
class GroupPatchTarget:
    """The async mutations a Group PATCH applies through."""

    rename: Callable[[str], Awaitable[None]]
    list_member_ids: Callable[[], Awaitable[list[uuid.UUID]]]
    add_member: Callable[[uuid.UUID], Awaitable[None]]
    remove_member: Callable[[uuid.UUID], Awaitable[None]]
    set_external_id: Callable[[str | None], Awaitable[None]] | None = None


def patch_error(detail: str, scim_type: str) -> HTTPException:
    """Build a 400 SCIM error exception carrying the RFC 7644 keyword."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=scim_error_body(status.HTTP_400_BAD_REQUEST, detail, scim_type),
    )


def parse_patch_operations(
    schema: ScimSchema,
    operations: Sequence[PatchOperationLike],
) -> list[ParsedOperation]:
    """Parse and validate every operation against *schema*.

    A no-path operation's value object is expanded into one operation per
    attribute key, so the resource applier only ever sees addressed paths.
    """
    if not operations:
        raise patch_error("A PatchOp request requires at least one operation", SCIM_TYPE_INVALID_VALUE)
    parsed: list[ParsedOperation] = []
    for operation in operations:
        verb = _parse_verb(operation.op)
        if operation.path is None:
            parsed.extend(_parse_no_path_operation(schema, verb, operation.value))
            continue
        path = _parse_path(schema, operation.path)
        value = _validate_operation_value(path, verb, operation.value)
        parsed.append(ParsedOperation(op=verb, path=path, value=value))
    return parsed


def apply_user_patch_operations(
    account: UserPatchTarget,
    schema: ScimSchema,
    operations: Sequence[PatchOperationLike],
) -> UserPatchOutcome:
    """Apply validated User PATCH operations to *account*.

    Returns the membership-scoped active requests; the caller routes them
    through the last-admin guard and ``deactivate_break_glass``.
    """
    deactivate_requested = False
    activate_requested = False
    external_id_changed = False
    external_id: str | None = None
    for operation in parse_patch_operations(schema, operations):
        attribute_name = operation.path.attribute.name
        if attribute_name == "userName":
            account.email = str(operation.value)
        elif attribute_name == "active":
            if operation.value is None:
                deactivate_requested = True
            elif operation.value:
                activate_requested = True
            else:
                deactivate_requested = True
        elif attribute_name == "name":
            account.display_name = _apply_name(account.display_name, operation)
        elif attribute_name == "externalId":
            external_id_changed = True
            external_id = None if operation.op == "remove" else str(operation.value)
        else:
            raise patch_error(
                f"Attribute '{operation.path.raw}' is not supported by the User PATCH engine",
                SCIM_TYPE_INVALID_PATH,
            )
    return UserPatchOutcome(
        deactivate_requested=deactivate_requested,
        activate_requested=activate_requested,
        external_id_changed=external_id_changed,
        external_id=external_id,
    )


async def apply_group_patch_operations(
    target: GroupPatchTarget,
    schema: ScimSchema,
    operations: Sequence[PatchOperationLike],
) -> None:
    """Apply validated Group PATCH operations through *target*."""
    for operation in parse_patch_operations(schema, operations):
        attribute_name = operation.path.attribute.name
        if attribute_name == "displayName":
            await target.rename(str(operation.value))
        elif attribute_name == "members":
            await _apply_group_members(target, operation)
        elif attribute_name == "externalId":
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
    await target.set_external_id(None if operation.op == "remove" else str(operation.value))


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


def _parse_no_path_operation(schema: ScimSchema, verb: str, value: Any) -> list[ParsedOperation]:
    if not isinstance(value, Mapping):
        raise patch_error("A PATCH operation without a path requires a value object", SCIM_TYPE_INVALID_VALUE)
    if not value:
        raise patch_error("A PATCH value object must not be empty", SCIM_TYPE_INVALID_VALUE)
    parsed: list[ParsedOperation] = []
    for raw_path, raw_value in value.items():
        if not isinstance(raw_path, str):
            raise patch_error("PATCH attribute paths must be strings", SCIM_TYPE_INVALID_VALUE)
        path = _parse_path(schema, raw_path)
        parsed.append(ParsedOperation(op=verb, path=path, value=_validate_operation_value(path, verb, raw_value)))
    return parsed


def _strip_schema_urn(schema: ScimSchema, raw_path: str) -> str:
    normalized = raw_path.strip()
    urn_prefix = f"{schema.urn.lower()}:"
    if normalized.lower().startswith(urn_prefix):
        return normalized[len(urn_prefix) :]
    return normalized


def _find_implemented_attribute(schema: ScimSchema, name: str, raw_path: str) -> ScimAttribute:
    try:
        attribute = schema.find(name)
    except KeyError:
        raise patch_error(f"Invalid attribute path '{raw_path}'", SCIM_TYPE_INVALID_PATH) from None
    if not attribute.implemented:
        raise patch_error(f"Invalid attribute path '{raw_path}'", SCIM_TYPE_INVALID_PATH)
    return attribute


def _find_implemented_sub_attribute(attribute: ScimAttribute, name: str, raw_path: str) -> ScimAttribute:
    try:
        sub_attribute = attribute.find_sub_attribute(name)
    except KeyError:
        raise patch_error(f"Invalid attribute path '{raw_path}'", SCIM_TYPE_INVALID_PATH) from None
    if not sub_attribute.implemented:
        raise patch_error(f"Invalid attribute path '{raw_path}'", SCIM_TYPE_INVALID_PATH)
    return sub_attribute


def _require_writable(attribute: ScimAttribute, raw_path: str) -> None:
    if attribute.mutability != READ_WRITE:
        raise patch_error(
            f"Attribute '{raw_path}' is {attribute.mutability} and cannot be modified",
            SCIM_TYPE_MUTABILITY,
        )


def _parse_path_filter(attribute: ScimAttribute, filter_text: str | None, raw_path: str) -> ValueFilter | None:
    if filter_text is None:
        return None
    if not attribute.multi_valued:
        raise patch_error(f"Path '{raw_path}' applies a value filter to a single-valued attribute", SCIM_TYPE_INVALID_PATH)
    return _parse_value_filter(attribute, filter_text, raw_path)


def _parse_path_sub_attribute(attribute: ScimAttribute, sub_name: str | None, raw_path: str) -> ScimAttribute | None:
    if sub_name is None:
        return None
    if attribute.multi_valued:
        raise patch_error(
            f"Path '{raw_path}' targets a sub-attribute of a multi-valued attribute",
            SCIM_TYPE_INVALID_PATH,
        )
    sub_attribute = _find_implemented_sub_attribute(attribute, sub_name, raw_path)
    _require_writable(sub_attribute, raw_path)
    return sub_attribute


def _parse_path(schema: ScimSchema, raw_path: str) -> PatchPath:
    normalized = _strip_schema_urn(schema, raw_path)
    match = _PATH_PATTERN.fullmatch(normalized)
    if match is None:
        raise patch_error(f"Invalid attribute path '{raw_path}'", SCIM_TYPE_INVALID_PATH)
    attribute = _find_implemented_attribute(schema, match.group("attribute"), raw_path)
    _require_writable(attribute, raw_path)
    value_filter = _parse_path_filter(attribute, match.group("filter"), raw_path)
    sub_attribute = _parse_path_sub_attribute(attribute, match.group("sub"), raw_path)
    return PatchPath(attribute=attribute, sub_attribute=sub_attribute, value_filter=value_filter, raw=normalized)


def _parse_value_filter(attribute: ScimAttribute, filter_text: str, raw_path: str) -> ValueFilter:
    match = _FILTER_PATTERN.fullmatch(filter_text.strip())
    if match is None:
        raise patch_error(f"Invalid value filter in path '{raw_path}'", SCIM_TYPE_INVALID_PATH)
    filter_attribute = _find_implemented_sub_attribute(attribute, match.group("attribute"), raw_path)
    return ValueFilter(attribute=filter_attribute, value=match.group("value"))


# ── Value validation ─────────────────────────────────────────────────


def _validate_operation_value(path: PatchPath, verb: str, raw_value: Any) -> Any:
    if verb == "remove":
        return _validate_remove_value(path, raw_value)
    if path.value_filter is not None:
        raise patch_error(
            f"Path '{path.raw}' selects a value filter, which only supports remove",
            SCIM_TYPE_INVALID_PATH,
        )
    if raw_value is None:
        raise patch_error(f"A {verb} operation for '{path.raw}' requires a value", SCIM_TYPE_INVALID_VALUE)
    return _coerce_path_target_value(path.target, raw_value, path.raw)


def _validate_remove_value(path: PatchPath, raw_value: Any) -> Any:
    if path.value_filter is not None:
        if raw_value is not None:
            raise patch_error(f"Removing '{path.raw}' must not carry a value", SCIM_TYPE_INVALID_VALUE)
        return None
    if path.attribute.name == "members" and path.sub_attribute is None:
        if raw_value is None:
            return None
        return _coerce_multi_complex(path.attribute, raw_value, path.raw)
    if raw_value is not None:
        raise patch_error(f"Removing '{path.raw}' must not carry a value", SCIM_TYPE_INVALID_VALUE)
    if path.target.required:
        raise patch_error(f"Attribute '{path.raw}' is required and cannot be removed", SCIM_TYPE_INVALID_VALUE)
    return None


def _coerce_path_target_value(attribute: ScimAttribute, value: Any, field: str) -> Any:
    if not attribute.implemented:
        raise patch_error(f"Invalid attribute path '{field}'", SCIM_TYPE_INVALID_PATH)
    if attribute.mutability != READ_WRITE:
        raise patch_error(f"Attribute '{field}' is {attribute.mutability} and cannot be modified", SCIM_TYPE_MUTABILITY)
    if attribute.type == TYPE_COMPLEX:
        if attribute.multi_valued:
            return _coerce_multi_complex(attribute, value, field)
        return _coerce_complex(attribute, value, field)
    return _coerce_scalar(attribute, value, field)


def _coerce_complex(attribute: ScimAttribute, value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise patch_error(f"Attribute '{field}' requires an object value", SCIM_TYPE_INVALID_VALUE)
    coerced: dict[str, Any] = {}
    for raw_name, raw_value in value.items():
        if not isinstance(raw_name, str):
            raise patch_error(f"Attribute '{field}' requires string sub-attribute names", SCIM_TYPE_INVALID_VALUE)
        sub_path = f"{field}.{raw_name}"
        try:
            sub_attribute = attribute.find_sub_attribute(raw_name)
        except KeyError:
            raise patch_error(f"Invalid attribute path '{sub_path}'", SCIM_TYPE_INVALID_PATH) from None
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
            f"Attribute '{field}' requires an object or an array of objects",
            SCIM_TYPE_INVALID_VALUE,
        )
    return [_coerce_complex(attribute, item, field) for item in items]


def _check_external_id_length(attribute: ScimAttribute, value: str, field: str) -> None:
    if attribute.name == "externalId" and len(value) > EXTERNAL_ID_MAX_LENGTH:
        raise patch_error(
            f"Attribute '{field}' exceeds the maximum length of {EXTERNAL_ID_MAX_LENGTH} characters",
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
        raise patch_error(f"Attribute '{field}' requires a boolean value", SCIM_TYPE_INVALID_VALUE)
    if not isinstance(value, str):
        raise patch_error(f"Attribute '{field}' requires a string value", SCIM_TYPE_INVALID_VALUE)
    if attribute.required and not value:
        raise patch_error(f"Attribute '{field}' is required", SCIM_TYPE_INVALID_VALUE)
    _check_external_id_length(attribute, value, field)
    return value


# ── User name projection ─────────────────────────────────────────────


def _split_name(display_name: str | None) -> tuple[str, str]:
    if not display_name:
        return "", ""
    parts = display_name.split(" ")
    return parts[0], " ".join(parts[1:])


def _join_name(given: str, family: str) -> str:
    if given and family:
        return f"{given} {family}"
    return given or family


def _apply_name(current: str | None, operation: ParsedOperation) -> str:
    given, family = _split_name(current)
    sub_attribute = operation.path.sub_attribute
    if sub_attribute is not None:
        return _apply_name_sub(given, family, operation.op, sub_attribute.name, str(operation.value))
    if operation.op == "remove":
        return ""
    return _apply_name_object(given, family, operation.op, operation.value)


def _apply_name_sub(given: str, family: str, op: str, sub_name: str, value: str) -> str:
    if op == "remove":
        if sub_name == "formatted":
            return _join_name(given, family)
        if sub_name == "givenName":
            return family
        return given
    if sub_name == "formatted":
        return value
    if sub_name == "givenName":
        return _join_name(value, family)
    return _join_name(given, value)


def _name_part(value: Mapping[str, Any], key: str, default: str) -> str:
    if key in value:
        return str(value[key])
    return default


def _apply_name_object(given: str, family: str, op: str, value: Mapping[str, Any]) -> str:
    if "formatted" in value:
        return str(value["formatted"])
    if op == "add":
        return _join_name(_name_part(value, "givenName", given), _name_part(value, "familyName", family))
    return _join_name(_name_part(value, "givenName", ""), _name_part(value, "familyName", ""))


# ── Group members ────────────────────────────────────────────────────


async def _apply_group_members(target: GroupPatchTarget, operation: ParsedOperation) -> None:
    value_filter = operation.path.value_filter
    if value_filter is not None:
        await _remove_filtered_group_members(target, value_filter)
        return
    if operation.op == "remove":
        await _remove_group_members(target, operation.value)
        return
    desired = _member_ids(operation.value)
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


def _member_ids(values: Sequence[Mapping[str, Any]]) -> list[uuid.UUID]:
    member_ids: list[uuid.UUID] = []
    for member in values:
        parsed = parse_member_uuid(member["value"])
        if parsed is None:
            raise patch_error(f"Invalid member value '{member['value']}'", SCIM_TYPE_INVALID_VALUE)
        member_ids.append(parsed)
    return list(dict.fromkeys(member_ids))
