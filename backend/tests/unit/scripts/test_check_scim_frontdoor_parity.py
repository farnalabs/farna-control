"""Unit tests for ``scripts/check_scim_frontdoor_parity.py`` (FAR-3235).

The gate exists because no shipped front door routed ``/scim`` and a SCIM
request therefore fell through to the SPA and was answered ``200 text/html``
(FAR-2956). These tests drive the real module - loaded from ``scripts/`` exactly
as the CLI runs it - so the parsing and the rules run for real:

* it PASSES on the current tree (every shipped front door is in parity), and
* it FAILS when a front door lacks the ``/scim/`` route, for both an nginx
  front door (block removed from a real file in a throwaway tree) and the Caddy
  front door (matcher + handler removed),
* and the negative branches that make the route unsafe are pinned: a plain (non
  ``^~``) prefix, a missing ``proxy_pass``, a missing body cap, a rate limit
  borrowing the ``/api`` bucket, a SPA fallback inside the block, a missing
  forwarding header, a Caddy handler placed after the SPA catch-all, and a new
  front door that is not registered.
"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "check_scim_frontdoor_parity.py"
    if _script_path.exists():
        break
else:  # pragma: no cover - the repository always ships the script
    raise RuntimeError("Could not locate scripts/check_scim_frontdoor_parity.py")

_loader = SourceFileLoader("check_scim_frontdoor_parity", str(_script_path))
_module = module_from_spec(spec_from_loader(_loader.name, _loader))
assert _module is not None, "could not build the parity-check module spec"
sys.modules[_loader.name] = _module
_loader.exec_module(_module)

REPO_ROOT = _module.DEFAULT_ROOT
FRONT_DOORS = _module.FRONT_DOORS


def _door(label: str) -> _module.FrontDoor:
    for door in FRONT_DOORS:
        if door.label == label:
            return door
    raise AssertionError(f"no front door labelled {label!r}")


# ---------------------------------------------------------------------------
# The two required proofs: passes now, fails when a location is missing
# ---------------------------------------------------------------------------
def test_current_tree_passes() -> None:
    """Every shipped front door on the real tree publishes the /scim/ route."""
    problems = _module.check_front_doors(REPO_ROOT)

    assert not problems, "\n".join(problems)


def test_missing_nginx_location_fails(tmp_path: Path) -> None:
    """A real nginx front door with its /scim/ block stripped is reported."""
    door = _door("nginx-default")
    text = (REPO_ROOT / door.path).read_text(encoding="utf-8")
    located = _module.find_nginx_scim_location(text)
    assert located is not None, "the real default.conf is expected to carry the SCIM location"
    stripped = text[: located[2]] + text[located[3] :]

    door_path = tmp_path / door.path
    door_path.parent.mkdir(parents=True, exist_ok=True)
    door_path.write_text(stripped, encoding="utf-8")

    problems = _module.check_front_doors(tmp_path, front_doors=(door,))

    assert problems, "a front door without a /scim/ location must fail the gate"
    assert any("no `location ^~ /scim/` block" in problem for problem in problems), problems


def test_missing_caddy_handler_fails(tmp_path: Path) -> None:
    """The Caddyfile with its @scim matcher and handler stripped is reported."""
    door = _door("caddy")
    text = (REPO_ROOT / door.path).read_text(encoding="utf-8")

    matcher = _module.find_caddy_scim_matcher(text)
    handle = _module.find_caddy_scim_handle(text)
    assert matcher is not None, "the real Caddyfile is expected to carry the @scim matcher"
    assert handle is not None, "the real Caddyfile is expected to carry the handle @scim block"
    # Strip the handler first (it comes after the matcher), then the matcher.
    stripped = text[: handle[0]] + text[handle[1] :]
    matcher = _module.find_caddy_scim_matcher(stripped)
    assert matcher is not None, "the matcher should survive removing the handler"
    stripped = stripped[: matcher[0]] + stripped[matcher[1] :]

    door_path = tmp_path / door.path
    door_path.parent.mkdir(parents=True, exist_ok=True)
    door_path.write_text(stripped, encoding="utf-8")

    problems = _module.check_front_doors(tmp_path, front_doors=(door,))

    assert problems, "a Caddyfile without an @scim matcher must fail the gate"
    assert any("no `@scim` matcher" in problem for problem in problems), problems


# ---------------------------------------------------------------------------
# nginx negative branches
# ---------------------------------------------------------------------------
_PREFIX_BLOCK = """    location ^~ /scim/ {
        client_max_body_size 2m;
        limit_req zone=scim burst=100 nodelay;
        limit_req_status 429;
        proxy_pass http://backend:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
"""

_BARE_PROXY_BLOCK = """    location = /scim {
        client_max_body_size 2m;
        limit_req zone=scim burst=100 nodelay;
        limit_req_status 429;
        proxy_pass http://backend:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
"""

_BARE_REDIRECT_BLOCK = """    location = /scim {
        absolute_redirect off;
        return 308 /scim/;
    }
"""


def _nginx_template(*, bare_block: str = _BARE_PROXY_BLOCK) -> str:
    """A minimal but complete nginx front door with a valid /scim/ route."""
    return "limit_req_zone $binary_remote_addr zone=scim:10m rate=50r/s;\nserver {\n    listen 80;\n    location / {\n        try_files $uri $uri/ /index.html;\n    }\n" + _PREFIX_BLOCK + bare_block + "}\n"


def _mutate_bare(text: str, needle: str, replacement: str) -> str:
    """Replace inside the exact ``location = /scim`` block only."""
    span = _module.find_nginx_scim_bare_location(text)
    assert span is not None, "the template is expected to carry the bare /scim block"
    block = text[span[0] : span[1]]
    mutated = block.replace(needle, replacement, 1)
    assert mutated != block, f"{needle!r} was not present in the bare /scim block"
    return text[: span[0]] + mutated + text[span[1] :]


def test_nginx_template_is_valid() -> None:
    """The baseline template passes, so each negative case below is a real mutation."""
    assert not _module.check_nginx(_nginx_template())


def test_nginx_missing_bare_proxy_is_rejected() -> None:
    """The bare `/scim` path needs its own exact proxy or it hits the SPA."""
    text = _nginx_template(bare_block="")

    problems = _module.check_nginx(text)

    assert any("bare /scim" in problem for problem in problems), problems


def test_nginx_legacy_bare_redirect_is_rejected() -> None:
    """AC12: the old `return 308 /scim/` form is not accepted as parity.

    The bare path must proxy to the backend and answer the SCIM error envelope;
    a redirect is a 308/HTML response and is rejected outright, on top of the
    missing proxied-block directives.
    """
    text = _nginx_template(bare_block=_BARE_REDIRECT_BLOCK)

    problems = _module.check_nginx(text)

    assert any("must proxy to the API, not redirect" in problem for problem in problems), problems
    assert any("bare /scim location does not `proxy_pass http://" in problem for problem in problems), problems


def test_nginx_bare_proxy_does_not_require_absolute_redirect_off() -> None:
    """A bare location that proxies to the API emits no redirect, so the directive is unnecessary."""
    text = _nginx_template()
    assert "absolute_redirect off" not in text
    assert not _module.check_nginx(text)


def test_nginx_bare_location_without_proxy_fails() -> None:
    """The exact location must proxy to the API; any non-proxy directive fails."""
    text = _mutate_bare(_nginx_template(), "proxy_pass http://backend:8000;", "return 200;")

    problems = _module.check_nginx(text)

    assert any("bare /scim location does not `proxy_pass http://" in problem for problem in problems), problems


def test_nginx_duplicate_bare_location_is_rejected() -> None:
    """A second exact `/scim` block is ambiguous and must be reported."""
    text = _nginx_template().replace(
        _BARE_PROXY_BLOCK,
        "    location = /scim {\n        return 308 /scim/;\n    }\n" + _BARE_PROXY_BLOCK,
        1,
    )

    problems = _module.check_nginx(text)

    assert any("exactly one exact" in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("needle", "replacement", "expected"),
    [
        ("client_max_body_size 2m;", "", "bare /scim location has no explicit `client_max_body_size`"),
        ("limit_req zone=scim burst=100 nodelay;", "limit_req zone=api burst=100 nodelay;", "bare /scim location uses the shared rate-limit zone"),
        ("limit_req_status 429;", "", "bare /scim location has no `limit_req_status 429`"),
        ("proxy_set_header X-Real-IP $remote_addr;", "", "bare /scim location does not forward `X-Real-IP`"),
        ("proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;", "", "bare /scim location does not forward `X-Forwarded-For`"),
        ("proxy_pass http://backend:8000;", "proxy_pass http://backend:8000;\n        try_files $uri /index.html;", "bare /scim location contains a SPA"),
    ],
)
def test_nginx_bare_unsafe_variants_are_rejected(needle: str, replacement: str, expected: str) -> None:
    """The bare proxy block is held to the same checks as the /scim/ prefix block."""
    text = _mutate_bare(_nginx_template(), needle, replacement)

    problems = _module.check_nginx(text)

    assert problems, f"changing {needle!r} in the bare block should have produced a finding"
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("needle", "replacement", "expected"),
    [
        ("location ^~ /scim/", "location /scim/", "^~"),
        ("proxy_pass http://backend:8000;", "", "proxy_pass"),
        ("client_max_body_size 2m;", "", "client_max_body_size"),
        ("limit_req zone=scim burst=100 nodelay;", "limit_req zone=api burst=100 nodelay;", "scim"),
        ("limit_req_status 429;", "", "limit_req_status"),
        ("proxy_set_header X-Forwarded-Proto $scheme;", "", "X-Forwarded-Proto"),
        (
            "proxy_pass http://backend:8000;",
            "proxy_pass http://backend:8000;\n        try_files $uri /index.html;",
            "SPA",
        ),
    ],
)
def test_nginx_unsafe_variants_are_rejected(needle: str, replacement: str, expected: str) -> None:
    """Each way a /scim/ route can be made unsafe is a finding."""
    text = _nginx_template().replace(needle, replacement, 1)

    problems = _module.check_nginx(text)

    assert problems, f"removing/changing {needle!r} should have produced a finding"
    assert any(expected in problem for problem in problems), problems


def test_nginx_missing_zone_declaration_is_rejected() -> None:
    """The dedicated zone must be declared at file level, not only referenced."""
    text = _nginx_template().replace("limit_req_zone $binary_remote_addr zone=scim:10m rate=50r/s;\n", "", 1)

    problems = _module.check_nginx(text)

    assert any("zone=scim" in problem for problem in problems), problems


def test_nginx_duplicate_zone_is_rejected() -> None:
    """nginx refuses a duplicate zone name; the gate must catch it first."""
    text = _nginx_template().replace(
        "server {",
        "limit_req_zone $binary_remote_addr zone=scim:10m rate=50r/s;\nserver {",
        1,
    )

    problems = _module.check_nginx(text)

    assert any("more than once" in problem for problem in problems), problems


# ---------------------------------------------------------------------------
# Caddy negative branches
# ---------------------------------------------------------------------------
def _caddy_template() -> str:
    """A minimal Caddyfile with a valid /scim/ handler placed before the SPA."""
    return (
        ":8080 {\n"
        "    @api {\n"
        "        path /api/*\n"
        "    }\n"
        "    handle @api {\n"
        "        reverse_proxy localhost:8000\n"
        "    }\n"
        "    @scim {\n"
        "        path /scim /scim/*\n"
        "    }\n"
        "    handle @scim {\n"
        "        request_body {\n"
        "            max_size 2MB\n"
        "        }\n"
        "        rate_limit {\n"
        "            zone scim {\n"
        "                key {http.request.remote.host}\n"
        "                events 3000\n"
        "                window 1m\n"
        "            }\n"
        "        }\n"
        "        reverse_proxy localhost:8000 {\n"
        "            header_up X-Real-IP {http.request.remote.host}\n"
        "            header_up X-Forwarded-For {http.request.remote.host}\n"
        "            header_up X-Forwarded-Proto {scheme}\n"
        "        }\n"
        "    }\n"
        "    handle {\n"
        "        reverse_proxy localhost:5173\n"
        "    }\n"
        "}\n"
    )


def test_caddy_template_is_valid() -> None:
    """The baseline Caddy template passes."""
    assert not _module.check_caddy(_caddy_template())


def test_caddy_matcher_missing_bare_path_is_rejected() -> None:
    """`path /scim/*` alone leaves the bare `/scim` path to the SPA."""
    text = _caddy_template().replace("path /scim /scim/*", "path /scim/*", 1)

    problems = _module.check_caddy(text)

    assert any("bare `path /scim`" in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("needle", "replacement", "expected"),
    [
        ("path /scim /scim/*", "path /scim/*", "bare"),
        ("zone scim {", "zone api {", "scim"),
        ("max_size 2MB", "", "max_size"),
        ("header_up X-Forwarded-Proto {scheme}", "", "X-Forwarded-Proto"),
        ("reverse_proxy localhost:8000 {", "respond 200 {", "reverse_proxy"),
    ],
)
def test_caddy_unsafe_variants_are_rejected(needle: str, replacement: str, expected: str) -> None:
    """Each way the Caddy /scim/ route can be made unsafe is a finding."""
    text = _caddy_template().replace(needle, replacement, 1)

    problems = _module.check_caddy(text)

    assert problems, f"removing/changing {needle!r} should have produced a finding"
    assert any(expected in problem for problem in problems), problems


def test_caddy_handler_after_spa_catch_all_is_rejected() -> None:
    """A handler placed after the catch-all would never receive a /scim/ request."""
    text = _caddy_template()
    handle = _module.find_caddy_scim_handle(text)
    assert handle is not None
    handle_block = text[handle[0] : handle[1]]

    # Remove the handler from its correct place and append it at the very end of
    # the site block, i.e. AFTER the SPA catch-all.
    without = text[: handle[0]] + text[handle[1] :]
    stripped = without.rstrip()
    assert stripped.endswith("}"), "the template text must close the site block"
    moved = stripped[:-1] + handle_block + "\n}\n"

    problems = _module.check_caddy(moved)

    assert any("after the SPA catch-all" in problem for problem in problems), problems


# ---------------------------------------------------------------------------
# Discovery: a new, unregistered front door fails the gate
# ---------------------------------------------------------------------------
def test_unregistered_front_door_is_reported(tmp_path: Path) -> None:
    """A new nginx server block with a proxy_pass must be registered."""
    door = _door("nginx-default")
    real_text = (REPO_ROOT / door.path).read_text(encoding="utf-8")

    registered = tmp_path / door.path
    registered.parent.mkdir(parents=True, exist_ok=True)
    registered.write_text(real_text, encoding="utf-8")

    new_door = tmp_path / "deploy" / "nginx" / "extra.conf"
    new_door.write_text(real_text, encoding="utf-8")

    problems = _module.check_front_doors(tmp_path, front_doors=(door,))

    assert any("unregistered nginx front door" in problem for problem in problems), problems


def test_yml_front_door_is_discovered(tmp_path: Path) -> None:
    """A `.yml` file embedding a `server { ... proxy_pass ... }` is a front door."""
    door = _door("nginx-default")
    real_text = (REPO_ROOT / door.path).read_text(encoding="utf-8")

    front_door = tmp_path / "deploy" / "nginx" / "front-door.yml"
    front_door.parent.mkdir(parents=True, exist_ok=True)
    front_door.write_text(real_text, encoding="utf-8")

    discovered_nginx, _ = _module.discover_front_doors(tmp_path)
    assert "deploy/nginx/front-door.yml" in discovered_nginx

    problems = _module.check_front_doors(tmp_path, front_doors=())
    assert any("unregistered nginx front door 'deploy/nginx/front-door.yml'" in problem for problem in problems), problems


def test_caddyfile_variant_is_discovered_as_caddy(tmp_path: Path) -> None:
    """A `Caddyfile*` variant (not only the bare `Caddyfile`) is a Caddy door."""
    door = _door("caddy")
    real_text = (REPO_ROOT / door.path).read_text(encoding="utf-8")

    variant = tmp_path / "deploy" / "caddy" / "Caddyfile.prod"
    variant.parent.mkdir(parents=True, exist_ok=True)
    variant.write_text(real_text, encoding="utf-8")

    _, discovered_caddy = _module.discover_front_doors(tmp_path)
    assert "deploy/caddy/Caddyfile.prod" in discovered_caddy

    problems = _module.check_front_doors(tmp_path, front_doors=())
    assert any("unregistered Caddy front door 'deploy/caddy/Caddyfile.prod'" in problem for problem in problems), problems


def test_registry_covers_every_real_front_door() -> None:
    """The explicit registry matches what discovery finds on the real tree."""
    discovered_nginx, discovered_caddy = _module.discover_front_doors(REPO_ROOT)
    registered_nginx = {door.path for door in FRONT_DOORS if door.kind == "nginx"}
    registered_caddy = {door.path for door in FRONT_DOORS if door.kind == "caddy"}

    assert discovered_nginx == registered_nginx
    assert discovered_caddy == registered_caddy
