"""The SPA / StaticFiles layer refuses non-GET methods with 405 + ``Allow`` (FAR-2957).

DECISION (stated, and pinned here): a non-GET/HEAD request to the single-port SPA
or to its hashed assets is answered ``405 Method Not Allowed`` with
``Allow: GET, HEAD`` - not 404. The SPA serves the same ``index.html`` document
at every client-side route, so the resource exists and only the method is
unsupported; RFC 9110 section 15.5.6 requires an ``Allow`` header on a 405, and
this keeps the non-API layer consistent with every API 405.

Starlette's ``StaticFiles`` happens to set the header today, but this class
asserts the decision belongs to this application: the
``test_the_allow_header_does_not_depend_on_starlette`` case removes the
dependency's header and proves our layer still advertises ``Allow``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles
from starlette.testclient import TestClient

from farna.api.main import _AllowHeaderStaticFiles, _SpaFallbackStaticFiles

_INDEX = "<!doctype html><html><body>spa</body></html>"
_ASSET = "console.log('asset')"


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(_INDEX, encoding="utf-8")
    (tmp_path / "assets" / "app.js").write_text(_ASSET, encoding="utf-8")
    return tmp_path


@pytest.fixture
def spa_client(dist: Path) -> TestClient:
    """The two mounts exactly as ``_init_once_mount_spa`` builds them."""
    app = Starlette(
        routes=[
            Mount("/assets", app=_AllowHeaderStaticFiles(directory=dist / "assets")),
            Mount("/", app=_SpaFallbackStaticFiles(directory=dist, html=True)),
        ]
    )
    return TestClient(app)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_spa_deep_link_refuses_a_non_get_with_allow(spa_client: TestClient, method: str) -> None:
    response = spa_client.request(method, "/pipelines/123/edit")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_spa_asset_refuses_a_non_get_with_allow(spa_client: TestClient, method: str) -> None:
    response = spa_client.request(method, "/assets/app.js")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"


def test_spa_deep_link_still_serves_index_html_for_get(spa_client: TestClient) -> None:
    """The 405 decision must not turn a supported GET into a 404."""
    response = spa_client.get("/pipelines/123/edit")

    assert response.status_code == 200
    assert response.text == _INDEX
    assert response.headers["content-type"].startswith("text/html")


def test_asset_is_served_for_get(spa_client: TestClient) -> None:
    response = spa_client.get("/assets/app.js")

    assert response.status_code == 200
    assert response.text == _ASSET


@pytest.mark.parametrize("path", ["/scim", "/scim/v2/Users", "/scim/v2/Users/unknown"])
def test_scim_paths_are_not_served_the_spa_shell(spa_client: TestClient, path: str) -> None:
    """FAR-3554: the SCIM path space is excluded from the SPA fallback."""
    response = spa_client.get(path)

    assert response.status_code == 404
    assert _INDEX not in response.text


@pytest.mark.parametrize("path", ["/", "/pipelines/123/edit", "/scimfoo"])
def test_root_deep_links_and_scim_lookalikes_still_serve_index(spa_client: TestClient, path: str) -> None:
    response = spa_client.get(path)

    assert response.status_code == 200
    assert response.text == _INDEX


def test_the_allow_header_does_not_depend_on_starlette(monkeypatch: pytest.MonkeyPatch, dist: Path) -> None:
    """Prove-the-fix: strip the dependency's header and our layer still sets it.

    Without ``_AllowHeaderStaticFiles`` this 405 carries no ``Allow`` at all -
    exactly the defect the ticket reports. The override is what keeps the
    decision ours if a Starlette upgrade stops setting the header.
    """

    async def _bare_405(self: StaticFiles, path: str, scope: object) -> object:
        raise StarletteHTTPException(status_code=405)

    monkeypatch.setattr(StaticFiles, "get_response", _bare_405)
    app = Starlette(routes=[Mount("/", app=_SpaFallbackStaticFiles(directory=dist, html=True))])

    response = TestClient(app).post("/pipelines")

    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"
