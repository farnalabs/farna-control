#!/usr/bin/env python3
"""SCIM front-door parity gate (FAR-3235).

Every shipped reverse proxy must route ``/scim/`` to the API, so an IdP SCIM
request can never fall through to the SPA and be answered ``200 text/html``
(the original FAR-2956 symptom). The backend SCIM router lives under
``/scim/v2`` and is opt-in (``FARNA_CONTROL_SCIM_ENABLED``, default off). This
gate makes the front doors READY for the switch-on; it does not turn the router
on and does not care whether it is currently on.

What it asserts, per shipped front door:

* nginx - exactly one ``location ^~ /scim/`` block (a ``^~`` PREFIX location,
  so neither the ``location /`` SPA catch-all nor the static-extension regex can
  capture a SCIM path), with:
    - an exact ``location = /scim`` block that proxies the bare path (no
      trailing slash, which a ``^~ /scim/`` prefix does NOT match) to the API so
      it answers SCIM JSON instead of falling through to the SPA, held to the
      same directives as the prefix block below (a redirect is not accepted:
      AC12 requires a real SCIM response on the bare path),
    - an explicit ``client_max_body_size`` (its own cap, not an inherited one),
    - ``limit_req zone=scim`` backed by a file-level
      ``limit_req_zone ... zone=scim:`` (its own bucket, never ``/api``'s),
    - a ``limit_req_status 429`` throttle response,
    - the forwarding headers ``Host`` / ``X-Real-IP`` / ``X-Forwarded-For`` /
      ``X-Forwarded-Proto``,
    - no ``try_files ... index.html`` SPA fallback inside the block.
* Caddy - a ``@scim`` matcher for both the bare ``/scim`` path and ``/scim/*``
  and a ``handle @scim`` block that
  sits BEFORE the SPA catch-all, with an explicit ``request_body`` ``max_size``,
  a dedicated ``rate_limit`` ``zone scim`` (never the ``api`` zone) and the
  ``X-Real-IP`` / ``X-Forwarded-For`` / ``X-Forwarded-Proto`` forwarding
  headers.

The rule is deliberately PUBLIC: no mandatory CIDR allowlist is required,
because Entra ID does not publish stable egress ranges and a mandatory allowlist
would silently break provisioning. Each front door documents an optional
``allow``/``deny`` (nginx) or ``remote_ip`` (Caddy) restriction instead. Auth is
the backend's shared-secret bearer token, not network position.

The front-door set is DISCOVERED, not only listed: any file under ``deploy/``
(or ``frontend/Dockerfile*``) that defines a ``server {`` block and a
``proxy_pass`` is a shipped nginx front door and must be registered below, and
any ``Caddyfile``/``Caddyfile*`` variant is a shipped Caddy front door. The
glob covers every extension a shipped proxy config is written in (``.conf``,
``.yaml``, ``.yml``, ``Dockerfile*``, ``Caddyfile*``), including files directly
under ``deploy/`` (``**`` matches zero directories). A new front door that is not
registered fails this gate, so the set cannot drift.

Usage:
    python scripts/check_scim_frontdoor_parity.py
    python scripts/check_scim_frontdoor_parity.py --root <repo-root>

Exit codes:
    0  every discovered front door publishes the /scim/ route as required
    1  one or more front doors are missing it or are malformed
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

#: Repository root, derived from this script's location (``scripts/``).
DEFAULT_ROOT = Path(__file__).resolve().parent.parent

#: The SCIM path prefix the backend router is served under (``/scim/v2``).
SCIM_PREFIX = "/scim/"

#: Forwarding headers every proxied front door must send for a SCIM request.
FORWARDING_HEADERS = ("X-Real-IP", "X-Forwarded-For", "X-Forwarded-Proto")


@dataclass(frozen=True)
class FrontDoor:
    """One shipped reverse-proxy configuration."""

    label: str
    path: str
    kind: str  # "nginx" or "caddy"


#: Every shipped front door. The nginx set is also cross-checked against
#: discovery (``discover_front_doors``); this explicit list carries the human
#: label and the Caddy surface discovery cannot infer.
FRONT_DOORS: tuple[FrontDoor, ...] = (
    FrontDoor("nginx-default", "deploy/nginx/default.conf", "nginx"),
    FrontDoor("nginx-all-in-one", "deploy/nginx/all-in-one.conf", "nginx"),
    FrontDoor("nginx-fly", "deploy/fly/nginx.conf", "nginx"),
    FrontDoor(
        "helm-frontend-configmap",
        "deploy/helm/farna-control/templates/frontend-nginx-configmap.yaml",
        "nginx",
    ),
    FrontDoor("frontend-dockerfile", "frontend/Dockerfile.prod", "nginx"),
    FrontDoor("caddy", "deploy/caddy/Caddyfile", "caddy"),
)


# ---------------------------------------------------------------------------
# Small text helpers (kept pure so unit tests exercise the real logic)
# ---------------------------------------------------------------------------
def _block_after(text: str, start: int) -> str:
    """Return the brace-matched body that begins at ``start`` (just past ``{``)."""
    depth = 1
    cursor = start
    while cursor < len(text) and depth:
        char = text[cursor]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        cursor += 1
    if depth:
        raise ValueError("unbalanced braces")
    return text[start : cursor - 1]


#: ``location [modifier] <uri> {`` - the modifier is optional, as in real nginx.
_NGINX_LOCATION = re.compile(r"location\s+(?:(=|\^~|~\*|~)\s+)?([^\s{]+)\s*\{")
#: A file-level ``limit_req_zone`` declaration for the ``scim`` zone.
_NGINX_SCIM_ZONE = re.compile(r"limit_req_zone\s+[^;\s][^;]*\bzone=scim:(\d+[kKmMgG]?)\b[^;]*;")
#: ``limit_req zone=scim ...;`` inside a location.
_NGINX_SCIM_LIMIT_REQ = re.compile(r"limit_req\s+zone=scim\b[^;]*;")
#: A hard-coded ``zone=api`` (or any non-scim zone) inside the SCIM location.
_NGINX_FOREIGN_ZONE = re.compile(r"limit_req\s+zone=(?!scim\b)(\w+)")
#: The SPA fallback directive that must never appear inside the SCIM block.
_NGINX_SPA_FALLBACK = re.compile(r"try_files\s+[^;\s][^;]*index\.html\s*;")


def find_nginx_scim_location(text: str) -> tuple[str, str, int, int] | None:
    """Return ``(modifier, uri, span_start, span_end)`` for the SCIM PREFIX location.

    Only a location whose URI starts with the ``/scim/`` prefix is returned, so
    the exact bare-path block (``location = /scim``) is not mistaken for the
    prefix block. The span covers the whole ``location ... { ... }`` (keyword
    through the closing brace, end-exclusive), so a test can strip it precisely.
    ``None`` when no prefix location exists. The modifier is ``""`` when absent.
    """
    for match in _NGINX_LOCATION.finditer(text):
        modifier = match.group(1) or ""
        uri = match.group(2)
        if not uri.startswith(SCIM_PREFIX):
            continue
        body = _block_after(text, match.end())
        span_start = match.start()
        span_end = match.end() + len(body) + 1  # past the closing brace
        return modifier, uri, span_start, span_end
    return None


def find_nginx_scim_bare_location(text: str) -> tuple[int, int] | None:
    """Return the whole-span ``(start, end)`` of an exact ``location = /scim``.

    A ``^~ /scim/`` prefix does not match the bare ``/scim`` path (no trailing
    slash), so a separate exact location must catch it before the SPA does.
    ``None`` when it is absent.
    """
    for match in _NGINX_LOCATION.finditer(text):
        modifier = match.group(1) or ""
        uri = match.group(2)
        if modifier != "=" or uri != SCIM_PREFIX.rstrip("/"):
            continue
        body = _block_after(text, match.end())
        span_start = match.start()
        span_end = match.end() + len(body) + 1  # past the closing brace
        return span_start, span_end
    return None


def _check_nginx_bare_location(text: str) -> list[str]:
    """Problems with the exact ``location = /scim`` bare-path block (none=ok).

    The bare ``/scim`` path (no trailing slash) is not matched by ``^~ /scim/``,
    so it needs its own exact location that proxies to the API. AC12 requires a
    SCIM response on the bare path: a redirect (to ``/scim/`` or anywhere else)
    is HTML/3xx, not a SCIM document, so it is rejected and the bare block is
    held to the same body-cap, rate-limit, header and no-SPA directives as the
    prefix block.
    """
    bare = SCIM_PREFIX.rstrip("/")
    bare_locations = [match for match in _NGINX_LOCATION.finditer(text) if (match.group(1) or "") == "=" and match.group(2) == bare]
    if not bare_locations:
        return [f"no exact `location = {bare}` proxy: the bare {bare} path (no trailing slash) would fall through to the SPA"]

    problems: list[str] = []
    if len(bare_locations) != 1:
        problems.append(f"expected exactly one exact `location = {bare}` block, found {len(bare_locations)}")
    location = find_nginx_scim_bare_location(text)
    assert location is not None  # guarded by bare_locations above
    bare_block = text[location[0] : location[1]]
    if re.search(rf"return\s+30[1278]\s+{re.escape(SCIM_PREFIX)}\s*;", bare_block):
        problems.append(f"`location = {bare}` must proxy to the API, not redirect to {SCIM_PREFIX} (AC12 requires a SCIM response on the bare path)")
    problems.extend(_check_nginx_proxied_block(bare_block, location=f"bare {bare} location"))
    return problems


def _check_nginx_proxied_block(block: str, *, location: str) -> list[str]:
    """Problems with the directives inside a proxied SCIM location (none=ok)."""
    problems: list[str] = []
    if not re.search(r"proxy_pass\s+http://", block):
        problems.append(f"{location} does not `proxy_pass http://...` to the API upstream")
    if not re.search(r"client_max_body_size\s+\d+[kKmMgG]?\s*;", block):
        problems.append(f"{location} has no explicit `client_max_body_size` (its own body cap)")
    if not _NGINX_SCIM_LIMIT_REQ.search(block):
        problems.append(f"{location} has no `limit_req zone=scim` (its own rate-limit bucket)")
    foreign = _NGINX_FOREIGN_ZONE.search(block)
    if foreign:
        problems.append(f"{location} uses the shared rate-limit zone {foreign.group(1)!r}, not `scim`")
    if not re.search(r"limit_req_status\s+429\s*;", block):
        problems.append(f"{location} has no `limit_req_status 429` throttle response")
    if _NGINX_SPA_FALLBACK.search(block):
        problems.append(f"{location} contains a SPA `try_files ... index.html` fallback")
    problems.extend(f"{location} does not forward `{header}`" for header in FORWARDING_HEADERS if not re.search(rf"proxy_set_header\s+{re.escape(header)}\s+\S", block))
    return problems


def _check_nginx_scim_block(block: str) -> list[str]:
    """Problems with the directives inside the ``location ^~ /scim/`` block (none=ok)."""
    return _check_nginx_proxied_block(block, location="SCIM location")


def _check_nginx_zone_declaration(text: str) -> list[str]:
    """Problems with the file-level ``zone=scim`` declaration (none=ok).

    The dedicated zone declaration must exist at file level, and no zone may be
    declared for the same name twice (nginx refuses a duplicate).
    """
    if not _NGINX_SCIM_ZONE.search(text):
        return ["no file-level `limit_req_zone ... zone=scim:` declaration"]
    if len(_NGINX_SCIM_ZONE.findall(text)) != 1:
        return ["`zone=scim` is declared more than once (nginx rejects a duplicate zone)"]
    return []


def check_nginx(text: str) -> list[str]:
    """Return the problems with an nginx front door's ``/scim/`` route (empty=ok)."""
    located = find_nginx_scim_location(text)
    if located is None:
        return [f"no `location ^~ {SCIM_PREFIX}` block: a /scim/ request would fall through to the SPA"]
    modifier, uri, span_start, span_end = located
    block = text[span_start:span_end]

    problems: list[str] = []

    # Exactly one SCIM prefix location; a second one makes precedence ambiguous.
    scim_locations = [m for m in _NGINX_LOCATION.finditer(text) if m.group(2).startswith(SCIM_PREFIX)]
    if len(scim_locations) != 1:
        problems.append(f"expected exactly one SCIM prefix location, found {len(scim_locations)}")

    problems.extend(_check_nginx_bare_location(text))

    if modifier != "^~":
        problems.append(f"SCIM location {uri!r} must use the `^~` prefix modifier (found {modifier!r}) so the SPA catch-all and the static-extension regex cannot capture it")
    if not uri.rstrip().startswith(SCIM_PREFIX.rstrip("/")):
        problems.append(f"SCIM location serves {uri!r}, expected a {SCIM_PREFIX} prefix")

    problems.extend(_check_nginx_scim_block(block))
    problems.extend(_check_nginx_zone_declaration(text))

    return problems


#: Caddy ``@scim { path ... }`` matcher.
_CADDY_SCIM_MATCHER = re.compile(r"@scim\s*\{")
_CADDY_HANDLE_SCIM = re.compile(r"handle\s+@scim\s*\{")
_CADDY_CATCH_ALL = re.compile(r"\n\s*handle\s*\{")


def find_caddy_scim_matcher(text: str) -> tuple[int, int] | None:
    """Return the whole-span ``(start, end)`` of the ``@scim { ... }`` matcher."""
    match = _CADDY_SCIM_MATCHER.search(text)
    if match is None:
        return None
    body = _block_after(text, match.end())
    return match.start(), match.end() + len(body) + 1


def find_caddy_scim_handle(text: str) -> tuple[int, int] | None:
    """Return the whole-span ``(start, end)`` of the ``handle @scim { ... }`` body."""
    match = _CADDY_HANDLE_SCIM.search(text)
    if match is None:
        return None
    body = _block_after(text, match.end())
    return match.start(), match.end() + len(body) + 1


def check_caddy(text: str) -> list[str]:
    """Return the problems with a Caddyfile's ``/scim/*`` route (empty=ok)."""
    problems: list[str] = []

    matcher = find_caddy_scim_matcher(text)
    if matcher is None:
        return [f"no `@scim` matcher: a {SCIM_PREFIX} request would fall through to the SPA"]
    matcher_block = text[matcher[0] : matcher[1]]
    path_directive = re.search(r"path\s+([^}\n]*)", matcher_block)
    tokens = path_directive.group(1).split() if path_directive else []
    bare = SCIM_PREFIX.rstrip("/")
    if f"{SCIM_PREFIX}*" not in tokens:
        problems.append(f"`@scim` matcher does not match `path {SCIM_PREFIX}*`")
    if bare not in tokens:
        problems.append(f"`@scim` matcher does not match the bare `path {bare}` (no trailing slash)")

    handle = find_caddy_scim_handle(text)
    if handle is None:
        return [*problems, "no `handle @scim` block serves the matched route"]
    block = text[handle[0] : handle[1]]

    if not re.search(r"reverse_proxy\s+\S+", block):
        problems.append("`handle @scim` does not `reverse_proxy` to the backend")
    if not re.search(r"request_body\s*\{[^}]*max_size\s+\d+[kKmMgG]?[bB]?", block, re.DOTALL):
        problems.append("`handle @scim` has no explicit `request_body { max_size ... }` cap")
    zone = re.search(r"rate_limit\s*\{[^}]*zone\s+(\w+)\s*\{", block, re.DOTALL)
    if zone is None:
        problems.append("`handle @scim` has no `rate_limit { zone <name> { ... } }`")
    elif zone.group(1) != "scim":
        problems.append(f"`handle @scim` uses the shared rate-limit zone {zone.group(1)!r}, not `scim`")
    problems.extend(f"`handle @scim` does not forward `{header}`" for header in FORWARDING_HEADERS if not re.search(rf"header_up\s+{re.escape(header)}\s+\S", block))

    # Ordering: the SCIM handler must be reachable, i.e. before the SPA catch-all.
    catch_all = _CADDY_CATCH_ALL.search(text)
    if catch_all is None:
        problems.append("no SPA catch-all `handle {` found (cannot verify ordering)")
    elif text.index("handle @scim {") > catch_all.start():
        problems.append("`handle @scim` sits after the SPA catch-all, so /scim/ would never reach it")

    return problems


# ---------------------------------------------------------------------------
# Discovery: a new front door cannot slip past the registry
# ---------------------------------------------------------------------------
def _front_door_candidates(root: Path) -> list[Path]:
    """Files that could define a shipped reverse proxy.

    ``**`` matches zero or more directories, so a config placed directly under
    ``deploy/`` (not just in a subdirectory) is discovered too. Every extension a
    shipped proxy config is written in is covered: ``.conf``, ``.yaml``, ``.yml``,
    ``Dockerfile*`` and ``Caddyfile*`` variants.
    """
    globs = (
        "deploy/**/*.conf",
        "deploy/**/*.yaml",
        "deploy/**/*.yml",
        "deploy/**/Dockerfile*",
        "deploy/**/Caddyfile*",
        "frontend/Dockerfile*",
    )
    candidates: set[Path] = set()
    for pattern in globs:
        candidates.update(path for path in root.glob(pattern) if path.is_file())
    return sorted(candidates)


def discover_front_doors(root: Path) -> tuple[set[str], set[str]]:
    """Return ``(nginx_paths, caddy_paths)`` found under ``root``, repo-relative."""
    nginx_paths: set[str] = set()
    caddy_paths: set[str] = set()
    for path in _front_door_candidates(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative = path.relative_to(root).as_posix()
        if path.name.startswith("Caddyfile"):
            caddy_paths.add(relative)
        elif "server {" in text and "proxy_pass" in text:
            nginx_paths.add(relative)
    return nginx_paths, caddy_paths


def check_front_doors(
    root: Path = DEFAULT_ROOT,
    front_doors: tuple[FrontDoor, ...] = FRONT_DOORS,
) -> list[str]:
    """Return every parity problem across the front doors under ``root``."""
    problems: list[str] = []

    registered_nginx = {door.path for door in front_doors if door.kind == "nginx"}
    registered_caddy = {door.path for door in front_doors if door.kind == "caddy"}
    discovered_nginx, discovered_caddy = discover_front_doors(root)
    problems.extend(f"unregistered nginx front door {path!r}: add it to FRONT_DOORS and give it a /scim/ route" for path in sorted(discovered_nginx - registered_nginx))
    problems.extend(f"unregistered Caddy front door {path!r}: add it to FRONT_DOORS and give it a /scim/ route" for path in sorted(discovered_caddy - registered_caddy))
    problems.extend(f"registered nginx front door {path!r} was not found by discovery (is it a real server block?)" for path in sorted(registered_nginx - discovered_nginx))
    problems.extend(f"registered Caddy front door {path!r} was not found by discovery" for path in sorted(registered_caddy - discovered_caddy))

    for door in front_doors:
        path = root / door.path
        if not path.is_file():
            problems.append(f"{door.label}: {door.path} does not exist")
            continue
        text = path.read_text(encoding="utf-8")
        checker = check_nginx if door.kind == "nginx" else check_caddy
        problems.extend(f"{door.label} ({door.path}): {problem}" for problem in checker(text))

    return problems


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: 0 when every front door is in parity, 1 otherwise."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="repository root to check")
    args = parser.parse_args(argv)

    problems = check_front_doors(args.root)
    if problems:
        print("SCIM front-door parity FAILED:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            f"\n{len(problems)} problem(s). Every shipped front door must route {SCIM_PREFIX} to the API (FAR-3235).",
            file=sys.stderr,
        )
        return 1

    print(f"SCIM front-door parity OK: {len(FRONT_DOORS)} shipped front doors all route {SCIM_PREFIX} to the API.")
    for door in FRONT_DOORS:
        print(f"  - {door.label}: {door.path} ({door.kind})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
