"""Unit tests for the flag-gated serve_spa mount (FAR-671 slice 3).

Locks: OFF (default) mounts NOTHING (Docker parity); ON serves the SPA with
the index fallback registered LAST (never shadowing /api or the explicitly
registered API routes), no-cache HTML, immutable hashed assets, the
runtime-config.js route, and the upload-limit / host-origin guardrails.

FAR-2563 adds the producer/consumer contract half: the installed bundles export
the names this module reads, and a bundle that exports a pre-rebrand spelling
must not be broken by the rename gate.

FAR-3054 scopes the index fallback: an unmatched ``/api`` path is answered with
the application's JSON problem document (404), never the 200 SPA shell, while
every non-API deep link still serves the shell.
"""

import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Mount
from starlette.testclient import TestClient

from farna.api import main as main_module
from farna.api.exception_handlers import http_exception_handler
from farna.api.main import _init_once_mount_spa
from farna.api.models.problem import ProblemDetail, ProblemType
from farna.launcher import env_contract
from tests.helpers.env_prefixes import retired_env_name

ASSET_NAME = "app-a1b2c3d4.js"


def _dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<html><body>SPA-SHELLO</body></html>", encoding="utf-8")
    (dist / "assets" / ASSET_NAME).write_text("console.log('hashed')", encoding="utf-8")
    return dist


def _plain_api_app() -> FastAPI:
    app = FastAPI()

    @app.api_route("/api/v1/collide", methods=["GET", "POST"])
    def collide() -> dict[str, bool]:
        return {"api_won": True}

    return app


def _spa_app(dist: Path, extra: dict[str, str] | None = None) -> tuple[FastAPI, TestClient]:
    app = _plain_api_app()
    env: dict[str, str] = {"FARNA_CONTROL_SERVE_SPA": "1", "FARNA_CONTROL_FRONTEND_DIST": str(dist)}
    env.update(extra or {})
    _init_once_mount_spa(app, env)
    return app, TestClient(app, base_url="http://127.0.0.1:18000")


def test_serve_spa_disabled_mounts_nothing() -> None:
    app = _plain_api_app()
    _init_once_mount_spa(app, {})
    static_mounts = [r for r in app.router.routes if isinstance(r, Mount) and r.name in ("spa", "spa-assets")]
    assert not static_mounts
    middleware_names = {item.cls.__name__ for item in app.user_middleware}
    assert "HostOriginMiddleware" not in middleware_names


def test_serve_spa_disabled_by_default() -> None:
    app = _plain_api_app()
    assert _init_once_mount_spa(app, {}) is False
    assert _init_once_mount_spa(app, {"FARNA_CONTROL_SERVE_SPA": "false"}) is False


def test_truthy_flag_refuses_missing_dist(tmp_path: Path) -> None:
    app = _plain_api_app()
    assert _init_once_mount_spa(app, {"FARNA_CONTROL_SERVE_SPA": "true", "FARNA_CONTROL_FRONTEND_DIST": str(tmp_path / "missing")}) is False


def test_serve_spa_on_serves_the_spa_shell(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)
    response = client.get("/")
    assert response.status_code == 200
    assert "SPA-SHELLO" in response.text
    assert response.headers["cache-control"] == "no-cache, must-revalidate"


def test_spa_fallback_serves_index_for_deep_links(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)
    response = client.get("/pipelines/unexisting-deep-link")
    assert response.status_code == 200
    assert "SPA-SHELLO" in response.text
    assert response.headers["cache-control"] == "no-cache, must-revalidate"


def test_hashed_assets_are_immutable(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)
    response = client.get(f"/assets/{ASSET_NAME}")
    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("public,")
    assert "max-age=31536000" in response.headers["cache-control"]
    assert "immutable" in response.headers["cache-control"]


def test_api_routes_are_never_shadowed_by_the_spa_fallback(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    app, client = _spa_app(dist)
    response = client.get("/api/v1/collide")
    assert response.status_code == 200
    assert response.json() == {"api_won": True}
    # The SPA fallback must be the LAST route: nothing after it can shadow it.
    last_route = app.router.routes[-1]
    assert isinstance(last_route, Mount)
    assert last_route.name == "spa"


# ---------------------------------------------------------------------------
# FAR-3054: an unmatched /api path is a JSON 404, never the SPA shell
# ---------------------------------------------------------------------------


def _problem_404_client(dist: Path) -> TestClient:
    """The real 404 seam: FastAPI plus the application's problem handler.

    ``main`` registers ``http_exception_handler`` for every
    ``StarletteHTTPException``, so re-raising the mount's 404 must surface the
    same RFC 9457 body here as it does in production.
    """
    app = _plain_api_app()
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    _init_once_mount_spa(app, {"FARNA_CONTROL_SERVE_SPA": "1", "FARNA_CONTROL_FRONTEND_DIST": str(dist)})
    return TestClient(app, base_url="http://127.0.0.1:18000")


@pytest.mark.parametrize("path", ["/api", "/api/v1/library", "/api/v1/nonexistent-thing"])
def test_unmatched_api_path_is_a_json_404_not_the_spa_shell(tmp_path: Path, path: str) -> None:
    """Prove-the-fix: without the API guard each of these answered 200 text/html."""
    dist = _dist(tmp_path)
    client = _problem_404_client(dist)

    response = client.get(path)

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    expected_type = ProblemDetail.from_type(ProblemType.NOT_FOUND, "not found").type
    assert body["type"] == expected_type
    assert body["type"].endswith(":not_found")
    assert body["status"] == 404
    assert "SPA-SHELLO" not in response.text


@pytest.mark.parametrize("path", ["/library", "/pipelines/unexisting-deep-link", "/apiary", "/scimfoo", "/scimulator/deep"])
def test_non_api_paths_still_fall_back_to_the_spa_shell(tmp_path: Path, path: str) -> None:
    """The guards are first-segment ``api``/``scim`` only: everything else is a SPA route.

    ``/apiary`` and ``/scimfoo`` are the discriminators that pin exact-segment
    matching - a bare ``startswith(...)`` would wrongly turn them into JSON 404s.
    """
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)

    response = client.get(path)

    assert response.status_code == 200
    assert "SPA-SHELLO" in response.text
    assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("path", ["/scim", "/scim/", "/scim/v2/Users", "/scim/v2/Users/unknown", "/scim/other"])
def test_unmatched_scim_path_is_a_json_404_not_the_spa_shell(tmp_path: Path, path: str) -> None:
    """FAR-3554: an unmatched SCIM path is 404, never index.html (SCIM disabled here)."""
    dist = _dist(tmp_path)
    client = _problem_404_client(dist)

    response = client.get(path)

    assert response.status_code == 404
    content_type = response.headers["content-type"].split(";")[0].strip()
    assert content_type in {"application/json", "application/scim+json"}
    body = response.json()
    if content_type == "application/json":
        expected_type = ProblemDetail.from_type(ProblemType.NOT_FOUND, "not found").type
        assert body["type"] == expected_type
        assert body["status"] == 404
    else:
        assert body["status"] == "404"
    assert "SPA-SHELLO" not in response.text


def test_runtime_config_route_serves_allowlisted_keys_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("FARNA_CONTROL_MONITOR_CONFIG", '{"targets": ["db"]}')
    monkeypatch.setenv("FARNA_CONTROL_AUTO_LOGIN_USERNAME", "demo")
    monkeypatch.setenv("FARNA_CONTROL_AUTO_LOGIN_PASSWORD", "demo-pw")
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)
    response = client.get("/runtime-config.js")
    assert response.status_code == 200
    body = response.text
    assert body.startswith("window.__FARNA_CONFIG__")
    assert '"monitor"' in body
    assert '"autoLogin"' in body
    assert response.headers["cache-control"].startswith("no-cache")


def test_runtime_config_route_excludes_ambient_env_values(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host:5432/farna_control")
    monkeypatch.delenv("FARNA_CONTROL_MONITOR_CONFIG", raising=False)
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)
    body = client.get("/runtime-config.js").text
    assert "postgresql" not in body
    assert "secret" not in body


def test_upload_limit_middleware_returns_413(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    _, client = _spa_app(dist)
    response = client.post("/api/v1/collide", content=b"x", headers={"Content-Length": str(51 * 1024 * 1024)})
    assert response.status_code == 413
    assert client.post("/api/v1/collide", content=b"{}", headers={"Content-Length": "2"}).status_code == 200


def test_host_origin_middleware_is_wired_when_serving(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    app, client = _spa_app(dist)
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403
    assert client.get("/", headers={"Host": "127.0.0.1"}).status_code == 200
    middleware_names = {item.cls.__name__ for item in app.user_middleware}
    assert "HostOriginMiddleware" in middleware_names
    assert "Mount" not in middleware_names


def test_lan_origin_via_the_mount_helper(tmp_path: Path) -> None:
    dist = _dist(tmp_path)
    _, client = _spa_app(dist, {"FARNA_CONTROL_LAN_ORIGINS": "192.168.1.10"})
    assert client.get("/", headers={"Host": "192.168.1.10"}).status_code == 200
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403


def test_a_pre_rebrand_lan_origins_spelling_is_not_honoured(tmp_path: Path) -> None:
    """Only the canonical LAN knob is read; a pre-rebrand spelling is ignored."""
    dist = _dist(tmp_path)
    stale = retired_env_name("LAN_ORIGINS")
    _, client = _spa_app(dist, {stale: "192.168.1.10"})

    assert client.get("/", headers={"Host": "192.168.1.10"}).status_code == 403


def test_unmatched_scim_path_when_scim_disabled_is_the_problem_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The native single-port installer default has SCIM disabled; still 404 JSON."""
    from types import SimpleNamespace

    from farna.api import exception_handlers

    monkeypatch.setattr(exception_handlers, "get_settings", lambda: SimpleNamespace(scim_enabled=False))
    dist = _dist(tmp_path)
    client = _problem_404_client(dist)

    for path in ("/scim", "/scim/v2/Users"):
        response = client.get(path)
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        body = response.json()
        expected_type = ProblemDetail.from_type(ProblemType.NOT_FOUND, "not found").type
        assert body["type"] == expected_type
        assert body["status"] == 404
        assert "SPA-SHELLO" not in response.text


# ---------------------------------------------------------------------------
# FAR-2563: the producer/consumer env contract
# ---------------------------------------------------------------------------


def test_mount_reads_the_registry_not_a_private_literal() -> None:
    """The mount must read the shared names, never its own copies of them."""
    assert main_module._SERVE_SPA_ENV == env_contract.SERVE_SPA_ENV
    assert main_module._FRONTEND_DIST_ENV == env_contract.FRONTEND_DIST_ENV


def test_canonical_producer_names_mount_the_spa(tmp_path: Path) -> None:
    """FAR-2563 regression: the canonical export names must serve the SPA.

    The shipped bundle launchers exported a pre-rebrand spelling while this
    module read the canonical ``FARNA_CONTROL_SERVE_SPA`` /
    ``FARNA_CONTROL_FRONTEND_DIST``, so the built SPA was never mounted and ``/``
    404'd on every installed app. There is no legacy fallback now: the launchers
    and this reader both use the canonical names, and the reader must mount the
    SPA when they are set.
    """
    dist = _dist(tmp_path)
    app = _plain_api_app()
    mounted = _init_once_mount_spa(app, {"FARNA_CONTROL_SERVE_SPA": "1", "FARNA_CONTROL_FRONTEND_DIST": str(dist)})

    assert mounted is True
    client = TestClient(app, base_url="http://127.0.0.1:18000")
    response = client.get("/")
    assert response.status_code == 200
    assert "SPA-SHELLO" in response.text


def test_a_stale_legacy_dist_is_never_read(tmp_path: Path) -> None:
    """Only the canonical name is read; a pre-rebrand spelling is ignored."""
    canonical = _dist(tmp_path / "canonical")
    stale = tmp_path / "stale"
    stale.mkdir()
    (stale / "index.html").write_text("<html><body>STALE-SHELL</body></html>", encoding="utf-8")
    legacy_dist = retired_env_name("FRONTEND_DIST")

    app = _plain_api_app()
    mounted = _init_once_mount_spa(
        app,
        {
            "FARNA_CONTROL_SERVE_SPA": "1",
            "FARNA_CONTROL_FRONTEND_DIST": str(canonical),
            legacy_dist: str(stale),
        },
    )

    assert mounted is True
    body = TestClient(app, base_url="http://127.0.0.1:18000").get("/").text
    assert "SPA-SHELLO" in body
    assert "STALE-SHELL" not in body


def test_requested_spa_without_a_dist_directory_is_refused_loudly(tmp_path: Path, caplog: Any) -> None:
    """Flag set + no dist must be an explicit ERROR, never a silent fallback.

    Serving the API only is correct here (the operator can still reach /healthz
    and diagnose), but it must leave an operator-visible record saying the SPA
    was refused, and ``/`` must not pretend to be the app shell.
    """
    app = _plain_api_app()
    caplog.set_level(logging.ERROR, logger="farna.api.main")

    mounted = _init_once_mount_spa(app, {"FARNA_CONTROL_SERVE_SPA": "1", "FARNA_CONTROL_FRONTEND_DIST": str(tmp_path / "missing")})

    assert mounted is False
    assert [record.getMessage() for record in caplog.records if "launcher.serve_spa_refused" in record.getMessage()]
    static_mounts = [r for r in app.router.routes if isinstance(r, Mount) and r.name in ("spa", "spa-assets")]
    assert not static_mounts
    assert TestClient(app, base_url="http://127.0.0.1:18000").get("/").status_code == 404


def test_requested_spa_with_no_dist_name_at_all_is_refused_loudly(caplog: Any) -> None:
    """The flag alone is a misconfiguration: no dist variable means nothing to serve."""
    caplog.set_level(logging.ERROR, logger="farna.api.main")
    app = _plain_api_app()

    assert _init_once_mount_spa(app, {"FARNA_CONTROL_SERVE_SPA": "1"}) is False
    assert [record.getMessage() for record in caplog.records if "launcher.serve_spa_refused" in record.getMessage()]
