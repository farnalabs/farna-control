"""SCIM 2.0 front-door end-to-end proof through the shipped reverse proxy (FAR-3237).

The original FAR-2956 failure was the SPA fallback answering a SCIM request with
``200 text/html``. The parity gate (``scripts/check_scim_frontdoor_parity.py``)
pins the proxy configs statically; this test proves the shipped front door
behaves end-to-end:

* it boots the shipped root compose stack (Postgres, Redis and the backend image
  built from ``backend/Dockerfile``) plus the shipped
  ``deploy/nginx/default.conf`` in an ``nginx:alpine`` front-door container and a
  fixture SPA shell;
* SCIM is enabled for a seeded target organisation with a strong bearer token
  and a throwaway team licence (``scim`` is an Identity entitlement);
* every assertion is made over HTTP through the published front-door port, not
  against the backend or an in-process test client:
  - unauthenticated ``GET /scim/v2/Users`` is the SCIM ``401`` error document
    (``application/scim+json``), never the SPA and never ``200``;
  - authenticated ``GET /scim/v2/Users`` is a ``200`` SCIM ``ListResponse``
    backed by the seeded organisation;
  - the SPA still answers ``/`` and an unknown client route, while
    ``/scim/v2/does-not-exist`` is the SCIM ``404 noTarget`` envelope and bare
    ``/scim`` redirects into ``/scim/`` with a relative ``Location`` that
    resolves on the published origin and port, where the target serves the
    unauthenticated SCIM ``401`` envelope;
  - the proxy body-size cap rejects an oversized SCIM request (``413``);
  - the API SCIM rate limit returns the SCIM ``429 tooMany`` envelope with
    ``Retry-After``.

Local run (from the repository root):

    uv run --project backend pytest backend/tests/e2e/scim_frontdoor \\
        -m e2e -q --tb=short --timeout=1800

Docker is required. The stack uses a unique compose project name, a unique
backend image tag and an ephemeral loopback front-door port; teardown removes
the project's containers, network and volumes in a ``finally``.
"""

from __future__ import annotations

import base64
import os
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
import pytest

from farna.core.license_signing import generate_team_license
from farna.core.registry.crypto import generate_keypair

pytestmark = [pytest.mark.docker, pytest.mark.e2e, pytest.mark.transport_allow_live_http]

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[3]
_ROOT_COMPOSE = _REPO_ROOT / "docker-compose.yml"
_OVERLAY_COMPOSE = _HERE / "docker-compose.scim-e2e.yml"
_SHIPPED_NGINX_CONF = _REPO_ROOT / "deploy" / "nginx" / "default.conf"
_SPA_FIXTURE = _HERE / "spa" / "index.html"

_SCIM_MEDIA_TYPE = "application/scim+json"
_ERROR_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:Error"
_LIST_RESPONSE_SCHEMA_URN = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
_SPA_MARKER = "farna-scim-frontdoor-e2e-spa-shell"
_STRONG_SCIM_TOKEN = "scim-frontdoor-e2e-7d41c9a2f0b84e63a15c7d90e2b64f18"
_RATE_LIMIT_REQUESTS = 4
_RATE_LIMIT_PROBE_TOKEN = "scim-frontdoor-e2e-rate-limit-probe-7f3e1c9a"
_OVERSIZED_BODY_BYTES = 2 * 1024 * 1024 + 1024
_SEEDED_ADMIN_USERNAME = "admin"

_DOCKER_INFO_TIMEOUT_S = 60
_IMAGE_BUILD_TIMEOUT_S = 1800
_START_SERVICES_TIMEOUT_S = 420
_SEED_TIMEOUT_S = 600
_FRONT_DOOR_READY_TIMEOUT_S = 300
_TEARDOWN_TIMEOUT_S = 180
_HTTP_TIMEOUT_S = 30
_BOUNDED_WAIT_SECONDS = 1

_CI_TRUTHY = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class ScimFrontdoorStack:
    """A started compose stack plus the host URL of its shipped front door."""

    project: str
    env: Mapping[str, str]
    compose_files: tuple[str, ...]
    base_url: str
    image_tag: str


# The base compose file publishes fixed loopback ports for local development.
# Resetting them in a temporary override keeps concurrent stacks from colliding
# while the checked-in overlay stays plain YAML (``!reset`` is a Compose-only
# tag that the repository's check-yaml hook cannot parse).
_PORT_RESET_OVERRIDE = """services:
  db:
    ports: !reset []
  redis:
    ports: !reset []
  backend:
    ports: !reset []
"""


def _compose_command(compose_files: tuple[str, ...], project: str, *args: str) -> list[str]:
    command = ["docker", "compose", "-p", project]
    for compose_file in compose_files:
        command.extend(["-f", compose_file])
    command.extend(args)
    return command


def _run(
    argv: list[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - fixed docker/pytest argv, no shell
            argv,
            env=dict(env) if env is not None else None,
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, returncode=124, stdout="", stderr=f"timed out after {timeout}s")


def _run_checked(label: str, argv: list[str], *, env: Mapping[str, str] | None = None, timeout: int) -> subprocess.CompletedProcess[str]:
    result = _run(argv, env=env, timeout=timeout)
    if result.returncode != 0:
        raise AssertionError(f"{label} failed (exit {result.returncode})\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
    return result


def _docker_daemon_problem() -> str | None:
    if shutil.which("docker") is None:
        return "docker CLI is not on PATH"
    result = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=_DOCKER_INFO_TIMEOUT_S)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        return f"docker info failed: {detail}"
    return None


def _require_docker() -> None:
    for required in (_ROOT_COMPOSE, _OVERLAY_COMPOSE, _SHIPPED_NGINX_CONF, _SPA_FIXTURE):
        if not required.is_file():
            raise AssertionError(f"SCIM front-door e2e input is missing: {required}")
    problem = _docker_daemon_problem()
    if problem is None:
        return
    if os.environ.get("CI", "").strip().lower() in _CI_TRUTHY:
        pytest.fail(f"Docker is required for the SCIM front-door e2e: {problem}")
    pytest.skip(f"Docker daemon is not reachable ({problem})")


def _build_stack_env() -> tuple[str, str, dict[str, str]]:
    project = f"farna-scim-e2e-{uuid.uuid4().hex[:10]}"
    image_tag = f"scim-e2e-{uuid.uuid4().hex[:10]}"
    org_id = str(uuid.uuid4())

    keypair = generate_keypair()
    license_key = generate_team_license(
        "SCIM Front-door E2E",
        private_key_hex=keypair["private_key"],
        org_id=org_id,
    )

    env = {key: value for key, value in os.environ.items() if not key.startswith(("SCIM_E2E_", "FARNA_CONTROL_SCIM_", "FARNA_CONTROL_LICENSE_"))}
    env.update(
        {
            "POSTGRES_PASSWORD": secrets.token_hex(16),
            "FERNET_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
            "SCIM_E2E_IMAGE_TAG": image_tag,
            "SCIM_E2E_ORG_ID": org_id,
            "SCIM_E2E_SCIM_TOKEN": _STRONG_SCIM_TOKEN,
            "SCIM_E2E_LICENSE_KEY": license_key,
            "SCIM_E2E_LICENSE_PUBLIC_KEY": keypair["public_key"],
            "SCIM_E2E_RATE_LIMIT_REQUESTS": str(_RATE_LIMIT_REQUESTS),
        }
    )
    return project, image_tag, env


def _front_door_port(compose_files: tuple[str, ...], project: str, env: Mapping[str, str]) -> int:
    result = _run_checked(
        "docker compose port scim-e2e-frontdoor 80",
        _compose_command(compose_files, project, "port", "scim-e2e-frontdoor", "80"),
        env=env,
        timeout=60,
    )
    line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if not line.startswith("127.0.0.1:"):
        raise AssertionError(f"front door published an unexpected host binding: {line!r}")
    return int(line.rsplit(":", 1)[1])


def _wait_for_api_liveness(base_url: str) -> None:
    deadline = time.monotonic() + _FRONT_DOOR_READY_TIMEOUT_S
    last_error = "no response yet"
    with httpx.Client(base_url=base_url, timeout=_HTTP_TIMEOUT_S, follow_redirects=False) as client:
        while time.monotonic() < deadline:
            try:
                response = client.get("/healthz")
                if response.status_code == 200 and response.json().get("status") == "ok":
                    return
                last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            except (httpx.HTTPError, ValueError) as exc:
                last_error = str(exc)
            time.sleep(_BOUNDED_WAIT_SECONDS)
    raise AssertionError(f"front door did not serve an API liveness response within {_FRONT_DOOR_READY_TIMEOUT_S}s: {last_error}")


def _teardown(project: str, env: Mapping[str, str], image_tag: str, compose_files: tuple[str, ...]) -> None:
    down = _run(
        _compose_command(compose_files, project, "down", "-v", "--remove-orphans", "--timeout", "30"),
        env=env,
        timeout=_TEARDOWN_TIMEOUT_S,
    )
    cleanup_failure = None if down.returncode == 0 else f"docker compose down failed (exit {down.returncode}): {down.stderr.strip()}"
    image_rm = _run(["docker", "image", "rm", "-f", f"farna-control-backend:{image_tag}"], env=env, timeout=120)
    if cleanup_failure is None and image_rm.returncode != 0 and "No such image" not in image_rm.stderr:
        cleanup_failure = f"removing the unique backend image failed (exit {image_rm.returncode}): {image_rm.stderr.strip()}"
    if cleanup_failure is not None:
        raise AssertionError(f"SCIM front-door e2e teardown failed: {cleanup_failure}")


def _start_stack(
    project: str,
    image_tag: str,
    env: Mapping[str, str],
    compose_files: tuple[str, ...],
) -> ScimFrontdoorStack:
    _run_checked(
        "build backend image",
        _compose_command(compose_files, project, "build", "backend"),
        env=env,
        timeout=_IMAGE_BUILD_TIMEOUT_S,
    )
    _run_checked(
        "start db and redis",
        _compose_command(compose_files, project, "up", "-d", "--wait", "--wait-timeout", "300", "db", "redis"),
        env=env,
        timeout=_START_SERVICES_TIMEOUT_S,
    )
    _run_checked(
        "seed SCIM target organisation",
        _compose_command(compose_files, project, "run", "--rm", "--no-deps", "scim-e2e-seed"),
        env=env,
        timeout=_SEED_TIMEOUT_S,
    )
    _run_checked(
        "start backend and shipped nginx front door",
        _compose_command(compose_files, project, "up", "-d", "--no-build", "backend", "scim-e2e-frontdoor"),
        env=env,
        timeout=_START_SERVICES_TIMEOUT_S,
    )
    base_url = f"http://127.0.0.1:{_front_door_port(compose_files, project, env)}"
    _wait_for_api_liveness(base_url)
    return ScimFrontdoorStack(
        project=project,
        env=env,
        compose_files=compose_files,
        base_url=base_url,
        image_tag=image_tag,
    )


@pytest.fixture(scope="module")
def scim_stack() -> Generator[ScimFrontdoorStack, None, None]:
    _require_docker()
    project, image_tag, env = _build_stack_env()
    with tempfile.TemporaryDirectory(prefix="farna-scim-e2e-") as temp_dir:
        port_reset_path = Path(temp_dir) / "ports-reset.yml"
        port_reset_path.write_text(_PORT_RESET_OVERRIDE, encoding="utf-8")
        compose_files = (str(_ROOT_COMPOSE), str(_OVERLAY_COMPOSE), str(port_reset_path))
        try:
            stack = _start_stack(project, image_tag, env, compose_files)
            yield stack
        finally:
            _teardown(project, env, image_tag, compose_files)


def _client(stack: ScimFrontdoorStack) -> httpx.Client:
    return httpx.Client(base_url=stack.base_url, timeout=_HTTP_TIMEOUT_S, follow_redirects=False)


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


def _assert_scim_error(response: httpx.Response, status_code: int, *, scim_type: str | None = None) -> dict[str, object]:
    assert response.status_code == status_code, response.text
    assert _media_type(response) == _SCIM_MEDIA_TYPE, response.headers.get("content-type")
    assert _SPA_MARKER not in response.text
    body = response.json()
    assert body["schemas"] == [_ERROR_SCHEMA_URN]
    assert body["status"] == str(status_code)
    assert isinstance(body["detail"], str)
    assert body["detail"]
    if scim_type is not None:
        assert body["scimType"] == scim_type
    return body


def _assert_spa_response(response: httpx.Response) -> None:
    assert response.status_code == 200, response.text
    assert _media_type(response) == "text/html", response.headers.get("content-type")
    assert _SPA_MARKER in response.text


def test_unauthenticated_scim_request_is_scim_401_not_the_spa(scim_stack: ScimFrontdoorStack) -> None:
    with _client(scim_stack) as client:
        response = client.get("/scim/v2/Users")
    _assert_scim_error(response, 401)
    assert "SCIM token" in str(response.json()["detail"])


def test_authenticated_scim_users_is_a_scim_list_response(scim_stack: ScimFrontdoorStack) -> None:
    with _client(scim_stack) as client:
        response = client.get(
            "/scim/v2/Users",
            headers={"Authorization": f"Bearer {_STRONG_SCIM_TOKEN}"},
        )
    assert response.status_code == 200, response.text
    assert _media_type(response) == _SCIM_MEDIA_TYPE, response.headers.get("content-type")
    assert _SPA_MARKER not in response.text
    body = response.json()
    assert body["schemas"] == [_LIST_RESPONSE_SCHEMA_URN]
    assert isinstance(body["Resources"], list)
    assert isinstance(body["totalResults"], int)
    usernames = {resource.get("userName") for resource in body["Resources"] if isinstance(resource, dict)}
    assert _SEEDED_ADMIN_USERNAME in usernames


def test_unknown_scim_path_is_scim_404_not_the_spa(scim_stack: ScimFrontdoorStack) -> None:
    with _client(scim_stack) as client:
        response = client.get(
            "/scim/v2/does-not-exist",
            headers={"Authorization": f"Bearer {_STRONG_SCIM_TOKEN}"},
        )
    _assert_scim_error(response, 404, scim_type="noTarget")


def test_spa_root_and_unknown_client_route_still_serve_the_spa(scim_stack: ScimFrontdoorStack) -> None:
    with _client(scim_stack) as client:
        root = client.get("/")
        unknown = client.get("/some/client/route")
        bare_scim = client.get("/scim")
    _assert_spa_response(root)
    _assert_spa_response(unknown)
    assert bare_scim.status_code == 308, bare_scim.text
    redirect_target = bare_scim.headers.get("location")
    assert redirect_target is not None
    published_origin = urlparse(scim_stack.base_url)
    assert redirect_target == "/scim/", f"expected a relative Location, got {redirect_target!r}"
    resolved_target = urljoin(f"{scim_stack.base_url}/", redirect_target)
    resolved_url = urlparse(resolved_target)
    assert resolved_url.scheme == published_origin.scheme
    assert resolved_url.hostname == published_origin.hostname
    assert resolved_url.port == published_origin.port
    assert resolved_url.path == "/scim/"
    with httpx.Client(base_url=scim_stack.base_url, timeout=_HTTP_TIMEOUT_S, follow_redirects=True) as client:
        redirected = client.get("/scim")
        scim_at_target = client.get(urljoin(resolved_target, "/scim/v2/Users"))
    assert redirected.history, "the bare /scim response must be a redirect"
    assert redirected.history[0].status_code == 308
    followed_url = urlparse(str(redirected.url))
    assert followed_url.scheme == published_origin.scheme
    assert followed_url.hostname == published_origin.hostname
    assert followed_url.port == published_origin.port
    assert followed_url.path == "/scim/"
    assert _media_type(redirected) != "text/html", redirected.text
    assert _SPA_MARKER not in redirected.text
    _assert_scim_error(scim_at_target, 401)
    assert "SCIM token" in str(scim_at_target.json()["detail"])


def test_oversized_scim_request_is_rejected_by_the_proxy(scim_stack: ScimFrontdoorStack) -> None:
    payload = b"x" * _OVERSIZED_BODY_BYTES
    with _client(scim_stack) as client:
        response = client.post(
            "/scim/v2/Users",
            content=payload,
            headers={
                "Authorization": f"Bearer {_STRONG_SCIM_TOKEN}",
                "Content-Type": _SCIM_MEDIA_TYPE,
            },
        )
    assert response.status_code == 413, response.text
    assert _SPA_MARKER not in response.text


def test_scim_rate_limit_returns_scim_429_with_retry_after(scim_stack: ScimFrontdoorStack) -> None:
    headers = {"Authorization": f"Bearer {_RATE_LIMIT_PROBE_TOKEN}"}
    responses: list[httpx.Response] = []
    with _client(scim_stack) as client:
        for _ in range(_RATE_LIMIT_REQUESTS + 3):
            response = client.get("/scim/v2/Users", headers=headers)
            responses.append(response)
            if response.status_code == 429:
                break
    limited = responses[-1]
    assert responses[-1].status_code == 429, f"expected a 429 within {len(responses)} probes, got {[r.status_code for r in responses]}"
    assert _media_type(limited) == _SCIM_MEDIA_TYPE, limited.headers.get("content-type")
    assert _SPA_MARKER not in limited.text
    retry_after = limited.headers.get("retry-after")
    assert retry_after is not None
    assert int(retry_after) >= 1
    body = limited.json()
    assert body["schemas"] == [_ERROR_SCHEMA_URN]
    assert body["status"] == "429"
    assert body["scimType"] == "tooMany"
    assert isinstance(body["detail"], str)
    assert body["detail"]
