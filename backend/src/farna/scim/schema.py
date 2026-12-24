"""SCIM 2.0 resource schema registry.

One immutable description of the SCIM attributes this install understands,
shared by the serialisers that render resources and by the features built on
top of it: the filter parser, the PATCH engine, schema discovery and
request validation.

The registry is data, not behaviour: importing it touches no database, no
settings object and no FastAPI app. Names, types and the RFC 7643 flags live
here exactly once, so a route, a filter parser and a discovery document cannot
disagree about what ``name.givenName`` is, how it is spelled, or whether it may
be written.

Truthfulness
------------
The registry describes more than the current serialisers emit, and says so.
Every attribute carries ``implemented``: ``False`` means this install does not
honour the attribute per RFC 7643 - a written value is discarded, or a value is
never returned - and ``note`` says which. Discovery therefore reads support
from the registry instead of inferring it from a name appearing in a list.

Common attributes
-----------------
RFC 7643 section 3.1 defines ``id``, ``externalId`` and ``meta`` as common to
every resource rather than as members of a resource schema's attribute list.
They are modelled here (``common=True``) because serialisation and validation
both need them, and :meth:`ScimSchema.to_dict` omits them from the published
attribute list, which is what section 7 requires. The one exception is
``externalId``, the identifier an IdP assigns, which the SCIM acceptance
contract (AC7) requires discovery to list.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

# ── Schema URNs (RFC 7643) ───────────────────────────────────────────

USER_SCHEMA_URN = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA_URN = "urn:ietf:params:scim:schemas:core:2.0:Group"
ENTERPRISE_USER_SCHEMA_URN = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"

#: The schema of a ``/Schemas`` document itself (RFC 7643 section 7).
SCHEMA_DOCUMENT_SCHEMA_URN = "urn:ietf:params:scim:schemas:core:2.0:Schema"
#: The schema of a ``/ResourceTypes`` document (RFC 7643 section 6).
RESOURCE_TYPE_SCHEMA_URN = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
#: Protocol messages the routes already emit.
LIST_RESPONSE_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:Error"
#: The protocol schema of a PATCH request body (RFC 7644 section 3.5.2).
PATCH_OP_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
SERVICE_PROVIDER_CONFIG_SCHEMA_URN = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"

#: The SCIM 2.0 protocol path prefix every SCIM route, error renderer and
#: discovery endpoint is built from.
SCIM_PATH_PREFIX = "/scim/v2"

#: Common (RFC 7643 section 3.1) attributes still published in a Schema's
#: attribute list. ``externalId`` is the identifier IdPs assign, and the SCIM
#: acceptance contract (AC7) requires discovery to advertise it.
_PUBLISHED_COMMON_ATTRIBUTES = frozenset({"externalId"})

#: The SCIM discovery collection paths (RFC 7643 sections 5-7). They are
#: relative to the public base URL and are the one source the meta.location
#: builders use.
SCHEMAS_ENDPOINT = f"{SCIM_PATH_PREFIX}/Schemas"
RESOURCE_TYPES_ENDPOINT = f"{SCIM_PATH_PREFIX}/ResourceTypes"
SERVICE_PROVIDER_CONFIG_ENDPOINT = f"{SCIM_PATH_PREFIX}/ServiceProviderConfig"

# ── RFC 7643 value vocabularies ──────────────────────────────────────

#: Maximum accepted length of a SCIM ``externalId`` (the persisted column width).
EXTERNAL_ID_MAX_LENGTH = 255

#: Maximum accepted length of a SCIM string attribute persisted in a
#: ``String(255)`` column (displayName, the name parts, the enterprise fields
#: and an email value). A longer value would reach the database and fail as a
#: DataError (503) instead of being refused as ``400 invalidValue``.
SCIM_STRING_MAX_LENGTH = 255

#: Maximum accepted length of the SCIM ``userName``, which maps to the
#: ``accounts.email`` ``String(320)`` column.
USERNAME_MAX_LENGTH = 320

#: Canonical names of the optional User attributes whose persisted state
#: distinguishes "never stored" (legacy fallback) from "explicitly unassigned
#: by PATCH remove". The JSONB ``scim_unassigned`` column stores the canonical
#: spellings of the explicitly unassigned attributes.
UNASSIGNED_DISPLAY_NAME = "displayName"
UNASSIGNED_NAME = "name"
UNASSIGNED_EMAILS = "emails"
UNASSIGNED_ACTIVE = "active"
UNASSIGNED_NAME_FORMATTED = "name.formatted"
UNASSIGNED_NAME_GIVEN = "name.givenName"
UNASSIGNED_NAME_MIDDLE = "name.middleName"
UNASSIGNED_NAME_FAMILY = "name.familyName"
UNASSIGNED_ATTRIBUTE_NAMES: tuple[str, ...] = (
    UNASSIGNED_DISPLAY_NAME,
    UNASSIGNED_NAME,
    UNASSIGNED_EMAILS,
    UNASSIGNED_ACTIVE,
    UNASSIGNED_NAME_FORMATTED,
    UNASSIGNED_NAME_GIVEN,
    UNASSIGNED_NAME_MIDDLE,
    UNASSIGNED_NAME_FAMILY,
)
_UNASSIGNED_CANONICAL = {name.lower(): name for name in UNASSIGNED_ATTRIBUTE_NAMES}


def normalize_unassigned_markers(raw: object) -> list[str]:
    """Normalise persisted/transient unassigned markers to canonical SCIM names."""
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    found = {_UNASSIGNED_CANONICAL[str(value).lower()] for value in raw if isinstance(value, str) and value.lower() in _UNASSIGNED_CANONICAL}
    return sorted(found)


def attribute_is_unassigned(raw: object, name: str) -> bool:
    """Whether *name* is explicitly unassigned in *raw* marker storage."""
    lowered = name.lower()
    return any(marker.lower() == lowered for marker in normalize_unassigned_markers(raw))


def bound_display_name(value: str) -> str:
    """Clamp a derived account display name to the ``String(255)`` column.

    ``givenName`` and ``familyName`` are each bounded by
    :data:`SCIM_STRING_MAX_LENGTH` and ``userName`` maps to the wider
    ``String(320)`` email column, so a display name derived by joining the name
    parts or falling back to the user name can exceed the account column.
    Clamping keeps an otherwise-valid SCIM request from failing at the database.
    """
    return value[:SCIM_STRING_MAX_LENGTH]


#: Attribute types (RFC 7643 section 2.2).
TYPE_STRING = "string"
TYPE_BOOLEAN = "boolean"
TYPE_COMPLEX = "complex"
TYPE_REFERENCE = "reference"
TYPE_DATETIME = "dateTime"
_TYPES = frozenset({TYPE_STRING, TYPE_BOOLEAN, TYPE_COMPLEX, TYPE_REFERENCE, TYPE_DATETIME})

#: Mutability (RFC 7643 section 7).
READ_ONLY = "readOnly"
READ_WRITE = "readWrite"
IMMUTABLE = "immutable"
_MUTABILITIES = frozenset({READ_ONLY, READ_WRITE, IMMUTABLE})

#: Returned behaviour (RFC 7643 section 7).
RETURNED_ALWAYS = "always"
RETURNED_DEFAULT = "default"
RETURNED_NEVER = "never"
RETURNED_REQUEST = "request"
_RETURNED_VALUES = frozenset({RETURNED_ALWAYS, RETURNED_DEFAULT, RETURNED_NEVER, RETURNED_REQUEST})

#: Uniqueness (RFC 7643 section 7).
UNIQUENESS_NONE = "none"
UNIQUENESS_SERVER = "server"
UNIQUENESS_GLOBAL = "global"
_UNIQUENESS_VALUES = frozenset({UNIQUENESS_NONE, UNIQUENESS_SERVER, UNIQUENESS_GLOBAL})

#: The note shared by the attributes the internal account model has no field
#: for: the attribute is described (so discovery can report the gap) but a
#: written value is discarded and nothing is returned.
_NOT_STORED = "Not stored: the internal account model has no field for this attribute, so a written value is discarded."

#: The note shared by the enterprise extension scalar attributes stored on the
#: org membership and echoed back on the User resource.
_MEMBERSHIP_ECHOED_NOTE = "Stored on the org membership and echoed."


@dataclass(frozen=True, slots=True)
class ScimAttribute:
    """One SCIM attribute definition (RFC 7643 section 7 attribute object).

    The first block of fields is the RFC vocabulary, published verbatim by
    :meth:`to_dict` for discovery. ``common``, ``implemented``, ``note`` and
    ``max_length`` are local metadata and are never published: ``common`` marks
    an RFC 7643 section 3.1 common attribute, ``implemented``/``note`` record
    whether this install honours the attribute (see the module docstring), and
    ``max_length`` bounds the persisted column width so an over-long string is
    refused as ``400 invalidValue`` rather than reaching the database.

    ``required`` on a sub-attribute of a multi-valued attribute means
    validation must reject the value when it is absent. It is only set on the
    multi-valued attributes this install actually writes (``members``): an
    attribute marked ``implemented=False`` has no write-validation contract, so
    it never carries ``required`` (see the module docstring on truthfulness).
    """

    name: str
    type: str
    description: str
    multi_valued: bool = False
    required: bool = False
    mutability: str = READ_WRITE
    returned: str = RETURNED_DEFAULT
    uniqueness: str = UNIQUENESS_NONE
    case_exact: bool = False
    sub_attributes: tuple[ScimAttribute, ...] = ()
    canonical_values: tuple[str, ...] = ()
    reference_types: tuple[str, ...] = ()
    common: bool = False
    implemented: bool = True
    note: str = ""
    max_length: int | None = None

    def __post_init__(self) -> None:
        # A typo in one of the RFC vocabularies would otherwise be published to
        # discovery as a capability claim, so the registry refuses to build.
        if self.type not in _TYPES:
            raise ValueError(f"{self.name}: unknown SCIM attribute type {self.type!r}")
        if self.mutability not in _MUTABILITIES:
            raise ValueError(f"{self.name}: unknown SCIM mutability {self.mutability!r}")
        if self.returned not in _RETURNED_VALUES:
            raise ValueError(f"{self.name}: unknown SCIM returned value {self.returned!r}")
        if self.uniqueness not in _UNIQUENESS_VALUES:
            raise ValueError(f"{self.name}: unknown SCIM uniqueness {self.uniqueness!r}")
        if self.sub_attributes and self.type != TYPE_COMPLEX:
            raise ValueError(f"{self.name}: only a complex attribute may declare sub-attributes")
        if len({sub.name.lower() for sub in self.sub_attributes}) != len(self.sub_attributes):
            raise ValueError(f"{self.name}: duplicate sub-attribute name")
        if self.canonical_values and self.type != TYPE_STRING:
            raise ValueError(f"{self.name}: canonical values apply only to string attributes")
        if self.reference_types and self.type != TYPE_REFERENCE:
            raise ValueError(f"{self.name}: reference types apply only to reference attributes")

    def find_sub_attribute(self, name: str) -> ScimAttribute:
        """Resolve a sub-attribute case-insensitively (RFC 7643 section 2.1)."""
        found = _match(self.sub_attributes, name)
        if found is None:
            raise KeyError(f"{self.name}.{name} is not a SCIM sub-attribute")
        return found

    def to_dict(self, *, implemented_only: bool = False) -> dict[str, object]:
        """Render the RFC 7643 section 7 attribute object discovery publishes.

        ``implemented_only`` drops sub-attributes this install does not honour,
        so a schema document never advertises an unimplemented capability. The
        default keeps the full declared shape for registry inspection.
        """
        document: dict[str, object] = {
            "name": self.name,
            "type": self.type,
            "multiValued": self.multi_valued,
            "description": self.description,
            "required": self.required,
            "caseExact": self.case_exact,
            "mutability": self.mutability,
            "returned": self.returned,
            "uniqueness": self.uniqueness,
        }
        if self.canonical_values:
            document["canonicalValues"] = list(self.canonical_values)
        if self.reference_types:
            document["referenceTypes"] = list(self.reference_types)
        if self.sub_attributes:
            published = (sub for sub in self.sub_attributes if not implemented_only or sub.implemented)
            document["subAttributes"] = [sub.to_dict(implemented_only=implemented_only) for sub in published]
        return document


@dataclass(frozen=True, slots=True)
class ScimSchema:
    """One resource (or extension) schema: its URN, resource type and attributes.

    ``resource_type`` and ``endpoint`` are the metadata the serialisers need to
    build ``meta.resourceType`` and ``meta.location``; an extension schema has
    no resource type of its own and leaves both at their defaults.
    """

    urn: str
    name: str
    description: str
    attributes: tuple[ScimAttribute, ...]
    resource_type: str = ""
    endpoint: str = ""
    extension: bool = False
    schema_extension_for: str = ""

    def __post_init__(self) -> None:
        seen = [attribute.name.lower() for attribute in self.attributes]
        if len(seen) != len(set(seen)):
            raise ValueError(f"{self.name}: duplicate attribute name")

    def find(self, path: str) -> ScimAttribute:
        """Resolve ``attribute`` or ``attribute.subAttribute`` case-insensitively.

        Raises ``KeyError`` for a name this schema does not declare. Filter
        parsing and PATCH path handling build their protocol errors on top of
        that; the registry itself has no HTTP opinion.
        """
        head, _, tail = path.partition(".")
        attribute = _match(self.attributes, head)
        if attribute is None:
            raise KeyError(f"{path!r} is not a {self.name} attribute")
        if not tail:
            return attribute
        return attribute.find_sub_attribute(tail)

    def to_dict(self, *, base_url: str | None = None) -> dict[str, object]:
        """Render the RFC 7643 section 7 Schema resource for discovery.

        Common attributes are omitted: section 3.1 defines them on every
        resource, so a schema document must not declare them again. The one
        exception is ``externalId``, the identifier IdPs assign, which the
        acceptance contract (AC7) requires discovery to list.
        Unimplemented attributes are omitted too: a schema document advertises
        the attributes a client may rely on, so it must not claim support for an
        attribute this install discards or never returns. When *base_url* is
        given the Schema resource's ``meta`` (section 3.1) is included.
        """
        document: dict[str, object] = {
            "schemas": [SCHEMA_DOCUMENT_SCHEMA_URN],
            "id": self.urn,
            "name": self.name,
            "description": self.description,
            "attributes": [attribute.to_dict(implemented_only=True) for attribute in self.attributes if attribute.implemented and (not attribute.common or attribute.name in _PUBLISHED_COMMON_ATTRIBUTES)],
        }
        if base_url is not None:
            document["meta"] = {
                "resourceType": "Schema",
                "location": f"{base_url.rstrip('/')}{SCHEMAS_ENDPOINT}/{self.urn}",
            }
        return document


def _match(attributes: tuple[ScimAttribute, ...], name: str) -> ScimAttribute | None:
    lowered = name.lower()
    return next((attribute for attribute in attributes if attribute.name.lower() == lowered), None)


def find_schema_by_urn(schemas: Sequence[ScimSchema], raw_urn: str) -> ScimSchema | None:
    """Resolve a schema by its URN case-insensitively; None when unknown."""
    lowered = raw_urn.strip().lower()
    return next((candidate for candidate in schemas if candidate.urn.lower() == lowered), None)


def strip_schema_urn_prefix(schemas: Sequence[ScimSchema], raw_path: str) -> tuple[ScimSchema, str] | None:
    """Split a leading schema-URN prefix from a path into the owning schema and remainder."""
    normalized = raw_path.strip()
    lowered = normalized.lower()
    for candidate in schemas:
        prefix = f"{candidate.urn.lower()}:"
        if lowered.startswith(prefix):
            return candidate, normalized[len(prefix) :]
    return None


# ── Attribute constructors ───────────────────────────────────────────
#
# The constructors exist only to keep the definitions below readable: one line
# per attribute instead of ten keyword arguments repeated fifty times.


def _string(
    name: str,
    description: str,
    *,
    required: bool = False,
    mutability: str = READ_WRITE,
    returned: str = RETURNED_DEFAULT,
    uniqueness: str = UNIQUENESS_NONE,
    case_exact: bool = False,
    canonical_values: tuple[str, ...] = (),
    common: bool = False,
    implemented: bool = True,
    note: str = "",
    max_length: int | None = None,
) -> ScimAttribute:
    return ScimAttribute(
        name=name,
        type=TYPE_STRING,
        description=description,
        required=required,
        mutability=mutability,
        returned=returned,
        uniqueness=uniqueness,
        case_exact=case_exact,
        canonical_values=canonical_values,
        common=common,
        implemented=implemented,
        note=note,
        max_length=max_length,
    )


def _boolean(
    name: str,
    description: str,
    *,
    required: bool = False,
    mutability: str = READ_WRITE,
    returned: str = RETURNED_DEFAULT,
    implemented: bool = True,
    note: str = "",
) -> ScimAttribute:
    return ScimAttribute(
        name=name,
        type=TYPE_BOOLEAN,
        description=description,
        required=required,
        mutability=mutability,
        returned=returned,
        implemented=implemented,
        note=note,
    )


def _reference(
    name: str,
    description: str,
    *,
    required: bool = False,
    mutability: str = READ_WRITE,
    returned: str = RETURNED_DEFAULT,
    reference_types: tuple[str, ...] = (),
    implemented: bool = True,
    note: str = "",
    max_length: int | None = None,
) -> ScimAttribute:
    return ScimAttribute(
        name=name,
        type=TYPE_REFERENCE,
        description=description,
        required=required,
        mutability=mutability,
        returned=returned,
        reference_types=reference_types,
        implemented=implemented,
        note=note,
        max_length=max_length,
    )


def _date_time(name: str, description: str, *, mutability: str = READ_WRITE, returned: str = RETURNED_DEFAULT) -> ScimAttribute:
    return ScimAttribute(name=name, type=TYPE_DATETIME, description=description, mutability=mutability, returned=returned)


def _complex(
    name: str,
    description: str,
    sub_attributes: tuple[ScimAttribute, ...],
    *,
    multi_valued: bool = False,
    required: bool = False,
    mutability: str = READ_WRITE,
    returned: str = RETURNED_DEFAULT,
    uniqueness: str = UNIQUENESS_NONE,
    common: bool = False,
    implemented: bool = True,
    note: str = "",
) -> ScimAttribute:
    return ScimAttribute(
        name=name,
        type=TYPE_COMPLEX,
        description=description,
        sub_attributes=sub_attributes,
        multi_valued=multi_valued,
        required=required,
        mutability=mutability,
        returned=returned,
        uniqueness=uniqueness,
        common=common,
        implemented=implemented,
        note=note,
    )


# ── Common attributes (RFC 7643 section 3.1) ─────────────────────────

_ID_ATTRIBUTE = _string(
    "id",
    "Unique identifier for the SCIM resource.",
    required=True,
    mutability=READ_ONLY,
    returned=RETURNED_ALWAYS,
    uniqueness=UNIQUENESS_GLOBAL,
    case_exact=True,
    common=True,
)

_EXTERNAL_ID_ATTRIBUTE = _string(
    "externalId",
    "The identifier an IdP assigns to the resource.",
    common=True,
    note="Persisted and echoed; unique within an organisation where present, not globally.",
    max_length=EXTERNAL_ID_MAX_LENGTH,
)

_META_ATTRIBUTE = _complex(
    "meta",
    "Resource metadata.",
    (
        _string(
            "resourceType",
            "The name of the resource type of the resource.",
            required=True,
            mutability=READ_ONLY,
        ),
        _date_time("created", "The DateTime the resource was added.", mutability=READ_ONLY),
        _date_time("lastModified", "The most recent DateTime the resource was updated.", mutability=READ_ONLY),
        _reference("location", "The URI of the resource.", mutability=READ_ONLY),
        _string(
            "version",
            "The version of the resource, an entity tag.",
            mutability=READ_ONLY,
            implemented=False,
            note="No entity tag is issued: ServiceProviderConfig advertises etag supported=false.",
        ),
    ),
    mutability=READ_ONLY,
    common=True,
)


# ── Core User (RFC 7643 section 4.1) ─────────────────────────────────

USER_SCHEMA = ScimSchema(
    urn=USER_SCHEMA_URN,
    name="User",
    resource_type="User",
    endpoint=f"{SCIM_PATH_PREFIX}/Users",
    description="User Account",
    attributes=(
        _ID_ATTRIBUTE,
        _EXTERNAL_ID_ATTRIBUTE,
        _string(
            "userName",
            "Unique identifier for the User, the email address the account signs in with.",
            required=True,
            uniqueness=UNIQUENESS_SERVER,
            max_length=USERNAME_MAX_LENGTH,
        ),
        _complex(
            "name",
            "The components of the User's name.",
            (
                _string("formatted", "The full name of the User, including all name parts.", max_length=SCIM_STRING_MAX_LENGTH),
                _string("givenName", "The given (first) name of the User.", max_length=SCIM_STRING_MAX_LENGTH),
                _string(
                    "middleName",
                    "The middle name of the User.",
                    note="Stored on the org membership and echoed when present.",
                    max_length=SCIM_STRING_MAX_LENGTH,
                ),
                _string("familyName", "The family (last) name of the User.", max_length=SCIM_STRING_MAX_LENGTH),
                _string("honorificPrefix", "An honorific prefix preceding the User's name.", implemented=False, note=_NOT_STORED),
                _string("honorificSuffix", "An honorific suffix succeeding the User's name.", implemented=False, note=_NOT_STORED),
            ),
        ),
        _string(
            "displayName",
            "The name displayed for the User, suitable for display to end-users.",
            note="Stored on the org membership and echoed; falls back to the account display name only when never stored (an explicit PATCH remove is omitted).",
            max_length=SCIM_STRING_MAX_LENGTH,
        ),
        _string("nickName", "The casual way to address the User.", implemented=False, note=_NOT_STORED),
        _reference(
            "profileUrl",
            "A URI that is a URL to the User's online profile.",
            reference_types=("external",),
            implemented=False,
            note=_NOT_STORED,
        ),
        _string("title", "The User's title, such as Vice President.", implemented=False, note=_NOT_STORED),
        _string("userType", "The User's relationship to the organization, such as Employee or Contractor.", implemented=False, note=_NOT_STORED),
        _string("preferredLanguage", "The User's preferred written or spoken language.", implemented=False, note=_NOT_STORED),
        _string("locale", "The User's default location for localization purposes.", implemented=False, note=_NOT_STORED),
        _string("timezone", "The User's time zone, in the IANA Time Zone Database format.", implemented=False, note=_NOT_STORED),
        _boolean(
            "active",
            "Whether the User is active: the account-global flag AND a live org membership (not deactivated).",
        ),
        _complex(
            "emails",
            "Email addresses for the User.",
            (
                _string("value", "The email address.", max_length=SCIM_STRING_MAX_LENGTH),
                _string(
                    "type",
                    "The email address type, such as work or home.",
                    canonical_values=("work", "home", "other"),
                ),
                _boolean("primary", "Whether this is the primary email address."),
                _string(
                    "display",
                    "A human-readable name, primarily used for display purposes.",
                    mutability=READ_ONLY,
                    implemented=False,
                    note="Not returned: each email carries value, type and primary only.",
                ),
            ),
            multi_valued=True,
            note="Persisted on the org membership with type and primary; when none is stored a primary work address is derived from userName (an explicit PATCH remove stays omitted). The emails.value filter matches every stored email value, falling back to userName only when none is stored.",
        ),
        _complex(
            "phoneNumbers",
            "Phone numbers for the User.",
            (
                _string("value", "The phone number."),
                _string(
                    "type",
                    "The phone number type, such as work or mobile.",
                    canonical_values=("work", "home", "mobile", "fax", "pager", "other"),
                ),
            ),
            multi_valued=True,
            implemented=False,
            note=_NOT_STORED,
        ),
        _complex(
            "groups",
            "The groups the User is a member of.",
            (
                _string("value", "The identifier of the group.", mutability=READ_ONLY),
                _reference("$ref", "The URI of the group.", mutability=READ_ONLY, reference_types=("Group",)),
                _string("display", "A human-readable name for the group.", mutability=READ_ONLY),
            ),
            multi_valued=True,
            mutability=READ_ONLY,
            note="Computed read-only from the user's team memberships in the organisation; never writable.",
        ),
        _META_ATTRIBUTE,
    ),
)


# ── Core Group (RFC 7643 section 4.2) ────────────────────────────────

GROUP_SCHEMA = ScimSchema(
    urn=GROUP_SCHEMA_URN,
    name="Group",
    resource_type="Group",
    endpoint=f"{SCIM_PATH_PREFIX}/Groups",
    description="Group",
    attributes=(
        _ID_ATTRIBUTE,
        _EXTERNAL_ID_ATTRIBUTE,
        _string(
            "displayName",
            "A human-readable name for the group, unique within the organisation.",
            required=True,
            uniqueness=UNIQUENESS_SERVER,
            max_length=SCIM_STRING_MAX_LENGTH,
        ),
        _complex(
            "members",
            "The members of the group.",
            (
                _string("value", "The identifier of the member.", required=True),
                _reference("$ref", "The URI of the member resource.", reference_types=("User", "Group")),
                _string(
                    "display",
                    "A human-readable name for the member.",
                    mutability=READ_ONLY,
                    implemented=False,
                    note="Not returned: a member reference carries value, $ref and type only.",
                ),
                _string("type", "The type of the member, such as User or Group.", canonical_values=("User", "Group")),
            ),
            multi_valued=True,
        ),
        _META_ATTRIBUTE,
    ),
)


# ── Enterprise User extension (RFC 7643 section 4.3) ─────────────────
#
# The scalar extension attributes and the manager value are stored on the org
# membership and echoed inside the extension object. The manager's displayName
# is resolved read-only when the manager is an organisation member with a
# display name of its own (not merely the userName fallback); the manager's
# $ref is echoed as the URI of the manager User resource.

ENTERPRISE_USER_SCHEMA = ScimSchema(
    urn=ENTERPRISE_USER_SCHEMA_URN,
    name="EnterpriseUser",
    description="Enterprise User",
    extension=True,
    schema_extension_for="User",
    attributes=(
        _string(
            "department",
            "The User's department within the enterprise.",
            note=_MEMBERSHIP_ECHOED_NOTE,
            max_length=SCIM_STRING_MAX_LENGTH,
        ),
        _string(
            "division",
            "The User's division within the enterprise.",
            note=_MEMBERSHIP_ECHOED_NOTE,
            max_length=SCIM_STRING_MAX_LENGTH,
        ),
        _string(
            "organization",
            "The User's organization within the enterprise.",
            note=_MEMBERSHIP_ECHOED_NOTE,
            max_length=SCIM_STRING_MAX_LENGTH,
        ),
        _string(
            "employeeNumber",
            "A string identifier, typically numeric, assigned to the User.",
            note=_MEMBERSHIP_ECHOED_NOTE,
            max_length=SCIM_STRING_MAX_LENGTH,
        ),
        _complex(
            "manager",
            "The User's manager.",
            (
                _string(
                    "value",
                    "The id of the SCIM resource representing the User's manager.",
                    note="Stored on the org membership as the supplied manager value and echoed.",
                    max_length=SCIM_STRING_MAX_LENGTH,
                ),
                _reference(
                    "$ref",
                    "The URI of the SCIM resource representing the User's manager.",
                    reference_types=("User",),
                    note="Echoed as the URI of the manager User resource whenever manager.value is stored.",
                    max_length=SCIM_STRING_MAX_LENGTH,
                ),
                _string(
                    "displayName",
                    "The displayName of the User's manager.",
                    mutability=READ_ONLY,
                    note="Resolved read-only when the manager is an organisation member with a display name of its own (not merely the userName fallback); omitted otherwise.",
                ),
            ),
            note="Persisted as the supplied manager value and echoed with its $ref; displayName is resolved read-only when the manager is an organisation member with a display name of its own (not merely the userName fallback).",
        ),
    ),
)


#: Every schema this install describes. Schema discovery publishes these from
#: ``/Schemas``; the extension is advertised as an extension, not as a resource
#: type of its own.
SCHEMAS: tuple[ScimSchema, ...] = (USER_SCHEMA, GROUP_SCHEMA, ENTERPRISE_USER_SCHEMA)


_MEMBER_REF_RENDERERS: Mapping[str, Callable[[str, str], str]] = MappingProxyType(
    {
        "value": lambda member_value, base_url: member_value,
        "$ref": lambda member_value, base_url: f"{base_url}{USER_SCHEMA.endpoint}/{member_value}",
        "type": lambda member_value, base_url: "User",
    }
)


def group_member_ref(member_value: str, base_url: str) -> dict[str, str]:
    """Build a Group ``members`` value from the registry's sub-attributes.

    A member reference is emitted only for the sub-attributes the registry
    marks implemented, so the reference shape is defined in one place instead
    of at every route that returns a group.
    """
    members = GROUP_SCHEMA.find("members")
    return {sub.name: _MEMBER_REF_RENDERERS[sub.name](member_value, base_url) for sub in members.sub_attributes if sub.implemented}


def assert_renderers(attributes: Sequence[ScimAttribute], renderers: Mapping[str, object]) -> None:
    """Fail loudly when a declared-implemented attribute has no renderer.

    A registry attribute added without a renderer would otherwise vanish from
    every response without an error. Every renderer mapping in the SCIM code
    (this module's member references and the routes' resource serialisers)
    asserts its coverage at import, so the failure is loud and immediate rather
    than a silently incomplete resource.
    """
    missing = tuple(attribute.name for attribute in attributes if attribute.implemented and attribute.name not in renderers)
    if missing:
        raise RuntimeError(f"SCIM attribute(s) {missing!r} are declared implemented but register no renderer")


def _validate_renderer_coverage() -> None:
    """Fail loudly at import when a declared-implemented sub-attribute has no renderer."""
    assert_renderers(GROUP_SCHEMA.find("members").sub_attributes, _MEMBER_REF_RENDERERS)


_validate_renderer_coverage()
