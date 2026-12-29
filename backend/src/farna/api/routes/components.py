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

from fastapi import APIRouter, HTTPException
from fastapi import status as http_status  # nosemgrep: loopvar-shadows-import

from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import require_permission_any_credential
from farna.auth.jwt import TenantPrincipal
from farna.components_inventory import ComponentsInventory, ComponentsInventoryError, load_generated_components_inventory

router = APIRouter(prefix="/api/v1", tags=["components"])

COMPONENTS_READ_PERMISSION = "components.read"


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


__all__ = ["COMPONENTS_READ_PERMISSION", "get_components_inventory", "router"]
