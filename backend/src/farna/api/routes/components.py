"""Read-only Components inventory surface (COMP-01, COMP-02, COMP-04).

The Components page lists the installed components declared in the pinned
version manifest: version or version source, digest, licence, pin source,
supported stack tuples, capability deltas and curatorial health. The payload is
the generated ``components_inventory.json`` artifact rendered from the version
manifest and drift-checked against it; the route is read-only and never edits
the inventory.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi import status as http_status  # nosemgrep: loopvar-shadows-import
from pydantic import BaseModel, ConfigDict, Field

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import require_permission_any_credential
from farna.auth.dependencies import get_current_tenant_user_or_api_key
from farna.auth.jwt import TenantPrincipal
from farna.component_compatibility import (
    ComponentCompatibilityRefusalError,
    ComponentCompatibilityReport,
    ComponentCompatibilitySelection,
    ComponentCompatibilityUnknownComponentError,
    build_compatibility_report,
    select_component_compatibility,
)
from farna.components_inventory import ComponentsInventory, ComponentsInventoryError, load_generated_components_inventory
from farna.core.audit_coverage import audited

router = APIRouter(prefix="/api/v1", tags=["components"])

COMPONENTS_READ_PERMISSION = "components.read"


class ComponentCompatibilitySelectionRequest(BaseModel):
    """A requested component selection for one stack tuple and version."""

    model_config = ConfigDict(extra="forbid")

    component_id: str = Field(min_length=1, max_length=256)
    stack_tuple: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=256)


@router.get(
    "/components",
    response_model=ComponentsInventory,
    responses={500: {"description": "Internal Server Error"}},
)
@handle_db_errors("components.get_inventory")
async def get_components_inventory(
    _principal: Annotated[TenantPrincipal, require_permission_any_credential(COMPONENTS_READ_PERMISSION)],
) -> ComponentsInventory:
    """Return the read-only Components inventory generated from the version manifest.

    The inventory is the committed generated artifact; a missing, malformed or
    schema-invalid artifact fails closed with 500 rather than serving an empty
    list that would read as "no components".
    """
    try:
        return load_generated_components_inventory()
    except ComponentsInventoryError as exc:
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Components inventory is unavailable: {exc}") from exc


def _load_inventory() -> ComponentsInventory:
    try:
        return load_generated_components_inventory()
    except ComponentsInventoryError as exc:
        raise HTTPException(status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Components inventory is unavailable: {exc}") from exc


@router.get(
    "/components/compatibility",
    response_model=ComponentCompatibilityReport,
    responses={500: {"description": "Internal Server Error"}},
)
@handle_db_errors("components.get_compatibility")
async def get_components_compatibility(
    _principal: Annotated[TenantPrincipal, require_permission_any_credential(COMPONENTS_READ_PERMISSION)],
    stack_tuple: Annotated[str, Query(min_length=1, max_length=256)],
    version: Annotated[str, Query(max_length=256)] = "",
) -> ComponentCompatibilityReport:
    """Explain every component's compatibility for a selected stack tuple and version.

    The report evaluates the generated compatibility declarations for each
    component and names why an unsupported stack, version or component
    declaration cannot be used.
    """
    inventory = _load_inventory()
    return build_compatibility_report(inventory, stack_tuple=stack_tuple, version=version)


@router.post(
    "/components/compatibility/selection",
    response_model=ComponentCompatibilitySelection,
    responses={
        404: {"description": "Unknown component"},
        409: {"description": "Unsupported stack, version or component declaration"},
        500: {"description": "Internal Server Error"},
    },
    dependencies=[
        Depends(
            audited(
                "component_compatibility_selected",
                "component_compatibility",
                principal_dep=get_current_tenant_user_or_api_key,
            )
        )
    ],
)
@handle_db_errors("components.select_compatibility")
async def select_component_compatibility_endpoint(
    request: ComponentCompatibilitySelectionRequest,
    _principal: Annotated[TenantPrincipal, require_permission_any_credential(COMPONENTS_READ_PERMISSION)],
) -> ComponentCompatibilitySelection:
    """Enforce component compatibility declarations for a selected stack and version.

    A compatible selection returns 200 with the declaration it relied on. An
    unsupported stack, unsupported version or incompatible component declaration
    fails closed with 409 and a named reason; an unknown component is 404.
    """
    inventory = _load_inventory()
    try:
        return select_component_compatibility(
            inventory,
            component_id=request.component_id,
            stack_tuple=request.stack_tuple,
            version=request.version,
        )
    except ComponentCompatibilityUnknownComponentError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=exc.reason) from exc
    except ComponentCompatibilityRefusalError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=exc.reason) from exc


__all__ = [
    "COMPONENTS_READ_PERMISSION",
    "ComponentCompatibilitySelectionRequest",
    "get_components_compatibility",
    "get_components_inventory",
    "router",
    "select_component_compatibility_endpoint",
]
