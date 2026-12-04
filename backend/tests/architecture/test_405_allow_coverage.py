"""Every 405 the API layer emits advertises an ``Allow`` header (FAR-2957).

The RC fuzz leg reported "Unsupported methods: a 405 was returned without an
``Allow`` header". Part (b) of FAR-2957 splits that into the API layer and the
SPA/StaticFiles layer. This file covers the API layer structurally:

* the app installs the shared ``http_exception_handler`` for
  ``StarletteHTTPException``, so every route-level 405 is rewritten to advertise
  the union of the methods the OpenAPI document declares for the path;
* that union is exactly the documented method set for EVERY documented path -
  not only the two resources the end-to-end unit test samples;
* a live 405 from a real multi-verb route carries the header.

The SPA/StaticFiles half (the non-API layer, decision: 405 with
``Allow: GET, HEAD``) is pinned in
``tests/unit/api/test_spa_static_files_405.py``.

SCIM note (FAR-2956): the ``/scim`` router is mounted only on
``FARNA_CONTROL_SCIM_ENABLED`` (production default off), so the SCIM paths are
absent from the document a deployment publishes. This file makes no assumption
either way: it derives the covered set from whatever document the app published,
so it is correct whether SCIM is mounted or not. The production default (off) is
pinned separately in ``tests/architecture/test_scim_feature_switch.py``, which
runs a clean interpreter where the pytest bootstrap below is not loaded.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

# The app import constructs the database engine during module import; keep this
# architecture test runnable standalone like the sibling route-coverage tests.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "a" * 32)
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("FARNA_CONTROL_ADMIN_PASSWORD", "test")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")

from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from farna.api.exception_handlers import http_exception_handler, union_allow_header
from farna.api.main import app

_API_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})


def _documented_methods(path_item: dict[str, Any]) -> set[str]:
    return {str(method).upper() for method in path_item if str(method).upper() in _API_METHODS}


def _request_for(template: str) -> Any:
    """The minimal request shape ``union_allow_header`` reads."""
    return SimpleNamespace(
        scope={"app": app, "route": SimpleNamespace(path=template), "path": template},
        url=SimpleNamespace(path=template),
    )


def test_the_shared_405_handler_is_installed_on_the_live_app() -> None:
    """A route-level 405 is rewritten by our handler, never served raw."""
    assert app.exception_handlers[StarletteHTTPException] is http_exception_handler


def test_every_documented_operation_advertises_exactly_its_documented_methods() -> None:
    """The union is right for EVERY documented path, not a sampled subset."""
    schema = app.openapi()
    covered = 0
    for template, path_item in schema["paths"].items():
        if not isinstance(path_item, dict):
            continue
        documented = _documented_methods(path_item)
        if not documented:
            continue
        allow = union_allow_header(_request_for(template))
        assert allow is not None, f"{template} declares {sorted(documented)} but produced no Allow header"
        advertised = {method.strip().upper() for method in allow.split(",") if method.strip()}
        assert advertised == documented, f"{template}: Allow={sorted(advertised)} declared={sorted(documented)}"
        covered += 1

    assert covered > 400, f"expected the whole documented API surface, saw {covered} paths"


def test_a_live_405_carries_an_allow_header() -> None:
    """Wiring check: the handler actually sits in front of a live route's 405."""
    response = TestClient(app).request("OPTIONS", "/api/v1/libraries")

    assert response.status_code == 405
    assert response.headers["allow"]
    advertised = {method.strip().upper() for method in response.headers["allow"].split(",") if method.strip()}
    declared = _documented_methods(app.openapi()["paths"]["/api/v1/libraries"])
    assert advertised == declared
