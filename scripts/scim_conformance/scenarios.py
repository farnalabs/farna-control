"""Built-in capture scenarios shaped like Okta and Microsoft Entra traffic.

Each scenario records a sequence of SCIM requests; it does not assert on the
responses. Recording a failure is the point: the acceptance contract decides
pass or fail from the captured exchange. The scenarios create their own
uniquely-suffixed user and group and clean them up at the end (the Okta scenario
deactivates the user instead of deleting it, because Okta never sends a user
DELETE), so a capture can be repeated against the same install.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from .core import CaptureSession, HttpResponse

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

USERS_PATH = "/scim/v2/Users"
USERS_GET_STEP = "users.get"
GROUPS_ADD_MEMBER_STEP = "groups.add-member"
GROUPS_REMOVE_MEMBER_STEP = "groups.remove-member"
GROUP_ID_MISSING = "groups.create did not return a resource id"
USER_ID_MISSING = "no user id to add"


@dataclass(frozen=True)
class Scenario:
    """A named capture scenario."""

    name: str
    description: str
    run: Callable[[CaptureSession], None]


def _json_object(response: HttpResponse) -> dict[str, object]:
    try:
        parsed = json.loads(response.body)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _resource_id(response: HttpResponse) -> str | None:
    value = _json_object(response).get("id")
    return value if isinstance(value, str) and value else None


def _discovery(session: CaptureSession) -> None:
    """The reads both IdPs perform before provisioning."""
    session.call("service-provider-config", "GET", "/scim/v2/ServiceProviderConfig")
    session.call("schemas", "GET", "/scim/v2/Schemas")
    session.call("resource-types", "GET", "/scim/v2/ResourceTypes")


def discovery(session: CaptureSession) -> None:
    """Record the discovery documents Okta and Entra read."""
    _discovery(session)


def okta_full_cycle(session: CaptureSession) -> None:
    """Record the Okta provisioning request shapes for a full user/group cycle."""
    suffix = session.suffix
    email = f"okta-scim-{suffix}@example.invalid"
    external_id = f"okta-{suffix}"
    group_name = f"okta-scim-group-{suffix}"

    _discovery(session)
    session.call(
        "users.filter-before-create",
        "GET",
        USERS_PATH,
        query={"filter": f'userName eq "{email}"'},
    )

    created = session.call(
        "users.create",
        "POST",
        USERS_PATH,
        body={
            "schemas": [USER_SCHEMA],
            "externalId": external_id,
            "userName": email,
            "name": {"givenName": "Scim", "familyName": "Okta"},
            "emails": [{"primary": True, "value": email, "type": "work"}],
            "active": True,
        },
    )
    user_id = _resource_id(created)

    if user_id is None:
        session.mark_skipped(USERS_GET_STEP, "users.create did not return a resource id")
    else:
        session.call(USERS_GET_STEP, "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.put.update-name",
            "PUT",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [USER_SCHEMA],
                "externalId": external_id,
                "userName": email,
                "name": {"givenName": "Scim", "familyName": "Okta-Updated"},
                "emails": [{"primary": True, "value": email, "type": "work"}],
                "active": True,
            },
        )
        session.call("users.get.after-update", "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.patch.deactivate",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "value": {"active": False}}],
            },
        )
        session.call("users.get.after-deactivate", "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.patch.reactivate",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "value": {"active": True}}],
            },
        )
        session.call("users.get.after-reactivate", "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.patch.unknown-path",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "path": "nickName", "value": "not-a-user-attribute"}],
            },
        )

    session.call(
        "users.filter.co",
        "GET",
        USERS_PATH,
        query={"filter": 'userName co "example"'},
    )

    group = session.call(
        "groups.create",
        "POST",
        "/scim/v2/Groups",
        body={
            "schemas": [GROUP_SCHEMA],
            "externalId": f"okta-group-{suffix}",
            "displayName": group_name,
            "members": [],
        },
    )
    group_id = _resource_id(group)

    if group_id is None:
        session.mark_skipped(GROUPS_ADD_MEMBER_STEP, GROUP_ID_MISSING)
        session.mark_skipped(GROUPS_REMOVE_MEMBER_STEP, GROUP_ID_MISSING)
    elif user_id is None:
        session.mark_skipped(GROUPS_ADD_MEMBER_STEP, USER_ID_MISSING)
        session.mark_skipped(GROUPS_REMOVE_MEMBER_STEP, USER_ID_MISSING)
    else:
        session.call(
            GROUPS_ADD_MEMBER_STEP,
            "PATCH",
            f"/scim/v2/Groups/{group_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "add", "path": "members", "value": [{"value": user_id}]}],
            },
        )
        session.call("groups.get.after-add", "GET", f"/scim/v2/Groups/{group_id}")
        session.call(
            GROUPS_REMOVE_MEMBER_STEP,
            "PATCH",
            f"/scim/v2/Groups/{group_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "remove", "path": f'members[value eq "{user_id}"]'}],
            },
        )
        session.call("groups.get.after-remove", "GET", f"/scim/v2/Groups/{group_id}")

    if user_id is not None:
        session.call(
            "users.patch.final-deactivate",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "value": {"active": False}}],
            },
        )
        session.call("users.get.final-active-state", "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.repost-same-external-id",
            "POST",
            USERS_PATH,
            body={
                "schemas": [USER_SCHEMA],
                "externalId": external_id,
                "userName": email,
                "name": {"givenName": "Scim", "familyName": "Okta"},
                "emails": [{"primary": True, "value": email, "type": "work"}],
                "active": True,
            },
        )
        session.call("users.get.after-repost", "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.patch.cleanup-deactivate",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "replace", "value": {"active": False}}],
            },
        )
        session.call("users.get.after-cleanup-deactivate", "GET", f"/scim/v2/Users/{user_id}")

    if group_id is not None:
        session.call("groups.delete", "DELETE", f"/scim/v2/Groups/{group_id}")


def entra_full_cycle(session: CaptureSession) -> None:
    """Record the Microsoft Entra provisioning request shapes for a full cycle."""
    suffix = session.suffix
    email = f"entra-scim-{suffix}@example.invalid"
    external_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"entra-scim-{suffix}"))
    probe_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"entra-test-connection-{suffix}"))
    group_name = f"entra-scim-group-{suffix}"

    _discovery(session)
    session.call(
        "provisioning-test-connection",
        "GET",
        USERS_PATH,
        query={"filter": f'externalId eq "{probe_id}"'},
    )
    session.call(
        "users.filter-before-create",
        "GET",
        USERS_PATH,
        query={"filter": f'userName eq "{email}"'},
    )

    created = session.call(
        "users.create",
        "POST",
        USERS_PATH,
        body={
            "schemas": [USER_SCHEMA],
            "externalId": external_id,
            "userName": email,
            "name": {"givenName": "Scim", "familyName": "Entra"},
            "emails": [{"primary": True, "value": email, "type": "work"}],
            "active": True,
        },
    )
    user_id = _resource_id(created)

    session.call(
        "users.filter.by-user-name",
        "GET",
        USERS_PATH,
        query={"filter": f'userName eq "{email}"'},
    )
    session.call(
        "users.filter.by-external-id",
        "GET",
        USERS_PATH,
        query={"filter": f'externalId eq "{external_id}"'},
    )

    if user_id is None:
        session.mark_skipped(USERS_GET_STEP, "users.create did not return a resource id")
    else:
        session.call(USERS_GET_STEP, "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.patch.deactivate-replace-capitalised",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "Replace", "path": "active", "value": False}],
            },
        )
        session.call("users.get.after-deactivate", "GET", f"/scim/v2/Users/{user_id}")
        session.call(
            "users.patch.reactivate-replace-capitalised",
            "PATCH",
            f"/scim/v2/Users/{user_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "Replace", "path": "active", "value": True}],
            },
        )
        session.call("users.get.after-reactivate", "GET", f"/scim/v2/Users/{user_id}")

    session.call(
        "users.filter.emails-value",
        "GET",
        USERS_PATH,
        query={"filter": 'emails.value eq "user@example.com"'},
    )

    group = session.call(
        "groups.create",
        "POST",
        "/scim/v2/Groups",
        body={
            "schemas": [GROUP_SCHEMA],
            "externalId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"entra-group-{suffix}")),
            "displayName": group_name,
            "members": [],
        },
    )
    group_id = _resource_id(group)

    if group_id is None:
        session.mark_skipped(GROUPS_ADD_MEMBER_STEP, GROUP_ID_MISSING)
        session.mark_skipped(GROUPS_REMOVE_MEMBER_STEP, GROUP_ID_MISSING)
    elif user_id is None:
        session.mark_skipped(GROUPS_ADD_MEMBER_STEP, USER_ID_MISSING)
        session.mark_skipped(GROUPS_REMOVE_MEMBER_STEP, USER_ID_MISSING)
    else:
        session.call(
            "groups.add-member-capitalised",
            "PATCH",
            f"/scim/v2/Groups/{group_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "Add", "path": "members", "value": [{"value": user_id}]}],
            },
        )
        session.call("groups.get.after-add", "GET", f"/scim/v2/Groups/{group_id}")
        session.call(
            "groups.remove-member-lowercase",
            "PATCH",
            f"/scim/v2/Groups/{group_id}",
            body={
                "schemas": [PATCH_SCHEMA],
                "Operations": [{"op": "remove", "path": f'members[value eq "{user_id}"]'}],
            },
        )
        session.call("groups.get.after-remove", "GET", f"/scim/v2/Groups/{group_id}")

    if group_id is not None:
        session.call("groups.delete", "DELETE", f"/scim/v2/Groups/{group_id}")
    if user_id is not None:
        session.call("users.delete", "DELETE", f"/scim/v2/Users/{user_id}")


SCENARIOS: dict[str, Scenario] = {
    "discovery": Scenario(
        name="discovery",
        description="ServiceProviderConfig, Schemas and ResourceTypes (AC7, AC12).",
        run=discovery,
    ),
    "okta-full-cycle": Scenario(
        name="okta-full-cycle",
        description="Okta-shaped user/group lifecycle, filters and PATCH bodies (AC1, AC3, AC4, AC5).",
        run=okta_full_cycle,
    ),
    "entra-full-cycle": Scenario(
        name="entra-full-cycle",
        description="Entra-shaped discovery, test connection, filters and PATCH bodies (AC2, AC3, AC4).",
        run=entra_full_cycle,
    ),
}
