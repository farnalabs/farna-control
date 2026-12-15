#!/usr/bin/env bash
# Composed check for the bundled all-in-one nginx -> uvicorn first-run path (FAR-3166).
#
# WHY THIS EXISTS
# The shipped Compose bundle refused browser first-run setup through its
# published port. The all-in-one image runs nginx and uvicorn in ONE container:
# nginx proxies /api/ to 127.0.0.1:8000 and sets X-Forwarded-For / X-Real-IP to
# the real remote address, and uvicorn runs WITH proxy headers (its default),
# so it rewrites ``request.client`` to that forwarded value. A host browser
# therefore appears to the setup route as a PRIVATE, NON-loopback peer
# (the docker-bridge gateway, e.g. 172.19.0.1), which the route used to refuse.
#
# The fix has the bundled nginx set ``X-Farna-Bundled-Proxy: 1`` with
# ``proxy_set_header`` (which OVERWRITES any client-supplied value) and makes
# the setup route trust the single forwarded hop only when that marker is
# present AND the resolved client is a single private/loopback address.
#
# WHAT THIS SCRIPT CHECKS
#   1. ``deploy/nginx/all-in-one.conf`` sets the marker on every backend proxy
#      location, and the OTHER shipped proxy configs (default.conf, fly) do
#      NOT set it (those paths stay fail-closed).
#   2. Running the REAL ``deploy/nginx/all-in-one.conf`` in front of a real
#      uvicorn (pinned to the production version) reproduces the exact request
#      shape the setup route sees: uvicorn's resolved client is the private
#      docker-bridge address, not loopback, and the marker is present.
#   3. A client-supplied marker/X-Forwarded-For cannot survive: nginx
#      overwrites the marker and appends the real address to XFF, producing the
#      multi-entry chain the route rejects. That is why the marker is proof of
#      the bundled path and not something a client can forge.
#
# It does NOT build the full all-in-one image (frontend build + uv sync is far
# too heavy for a check): the decision logic itself is covered by
# ``backend/tests/unit/api/test_setup.py`` (allowed private client, refused
# public client, refused multi-hop and spoofed chains, refused no-marker peer).
# This script proves the transport shape those tests model.
#
# USAGE
#   ./scripts/check-bundled-proxy-setup.sh
#   ./scripts/check-bundled-proxy-setup.sh --skip-runtime   # config assertions only
#
# EXIT CODES
#   0 every check passed; 1 a check failed (the failing check names the reason).
#
# Requirements: bash, python3, docker (unless --skip-runtime).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ALL_IN_ONE_CONF="${REPO_ROOT}/deploy/nginx/all-in-one.conf"
DEFAULT_CONF="${REPO_ROOT}/deploy/nginx/default.conf"
FLY_CONF="${REPO_ROOT}/deploy/fly/nginx.conf"
SKIP_RUNTIME=0

for arg in "$@"; do
  case "${arg}" in
    --skip-runtime) SKIP_RUNTIME=1 ;;
    -h | --help) sed -n '/^# USAGE$/,/^# EXIT CODES$/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: ${arg} (try --help)" >&2; exit 2 ;;
  esac
done

pass() { printf '  \033[32mPASS\033[0m %s\n' "$1"; }
fail() {
  printf '  \033[31mFAIL\033[0m %s\n' "$1" >&2
  if [[ -n ${2:-} ]]; then printf '       %s\n' "$2" >&2; fi
  exit 1
}

# ---------------------------------------------------------------------------
# 1. Static config assertions
# ---------------------------------------------------------------------------
echo "Checking bundled nginx configuration..."

python3 - "${ALL_IN_ONE_CONF}" "${DEFAULT_CONF}" "${FLY_CONF}" <<'PY' || fail "nginx config assertion failed" "the static checks above name the file and the missing/extra marker"
import re
import sys

all_in_one, default_conf, fly_conf = sys.argv[1:4]
MARKER = "proxy_set_header X-Farna-Bundled-Proxy 1;"


def read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def location_blocks(text: str) -> list[tuple[str, str]]:
    """Return [(location selector, block body)] for every ``location ... { }``.

    The selector keeps its modifier (``=``, ``^~``, ``~``, ``~*``) so a
    modifier-prefixed location such as ``location ^~ /scim/`` is matched rather
    than silently skipped - a skipped location is a backend proxy whose marker
    the loop below would never validate.
    """
    blocks: list[tuple[str, str]] = []
    for match in re.finditer(r"\blocation\s+(?:(=|\^~|~\*|~)\s+)?([^\s{]+)\s*\{", text):
        depth = 1
        index = match.end()
        while index < len(text) and depth:
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        modifier, uri = match.group(1), match.group(2)
        selector = f"{modifier} {uri}" if modifier else uri
        blocks.append((selector, text[match.end() : index - 1]))
    return blocks


bundled = read(all_in_one)
proxied = [
    (selector, body)
    for selector, body in location_blocks(bundled)
    if "proxy_pass http://127.0.0.1:8000" in body
]
if not proxied:
    raise SystemExit("all-in-one.conf has no backend proxy location - unexpected")
# Every backend proxy_pass must be captured by a location block. A mismatch
# means a location modifier was skipped, so that block's marker would go
# unchecked (the exact bug a bare `[^\s{]+` regex has on `location ^~ /scim/`).
backend_proxy_passes = bundled.count("proxy_pass http://127.0.0.1:8000;")
if len(proxied) != backend_proxy_passes:
    raise SystemExit(
        f"all-in-one.conf has {backend_proxy_passes} backend proxy_pass directive(s) "
        f"but the location parse captured {len(proxied)} - a location modifier is being skipped"
    )
for selector, body in proxied:
    if MARKER not in body:
        raise SystemExit(f"all-in-one.conf location {selector!r} proxies to the backend but does not set {MARKER!r}")
print(f"    {all_in_one}: {len(proxied)} backend proxy location(s) set the marker")

# The other shipped proxy paths must stay fail-closed: they are behind a
# multi-container / external proxy where the marker would not be trustworthy.
for path in (default_conf, fly_conf):
    if "X-Farna-Bundled-Proxy" in read(path):
        raise SystemExit(f"{path} must NOT set the bundled-proxy marker - only the single-container bundled nginx may claim it")
print(f"    {default_conf} and {fly_conf} do not set the marker (fail-closed paths)")
PY
pass "bundled nginx sets the marker; other proxy paths do not"

if [[ "${SKIP_RUNTIME}" -eq 1 ]]; then
  echo "Runtime check skipped (--skip-runtime)."
  exit 0
fi

# ---------------------------------------------------------------------------
# 2. Runtime check: REAL nginx config in front of REAL uvicorn
# ---------------------------------------------------------------------------
echo "Running bundled nginx -> uvicorn transport check..."
command -v docker >/dev/null 2>&1 || fail "docker is required for the runtime check" "install Docker or re-run with --skip-runtime"

# Read the production uvicorn version so the probe matches the image.
UVICORN_VERSION="$(python3 - "${REPO_ROOT}/backend/uv.lock" <<'PY'
import re
import sys

text = open(sys.argv[1], encoding="utf-8").read()
match = re.search(r'^name = "uvicorn"\nversion = "([^"]+)"', text, re.MULTILINE)
if not match:
    raise SystemExit("could not read the uvicorn version from backend/uv.lock")
print(match.group(1))
PY
)"
echo "    using uvicorn==${UVICORN_VERSION} (from backend/uv.lock)"

TMP="$(mktemp -d)"
CONTAINER="farna-bundled-proxy-check-$$"
IMAGE="farna-control-bundled-proxy-check:$$"

cleanup() {
  docker rm -f "${CONTAINER}" >/dev/null 2>&1 || true
  docker image rm -f "${IMAGE}" >/dev/null 2>&1 || true
  rm -rf "${TMP}"
}
trap cleanup EXIT

# Copy the REAL config verbatim into the build context (never a re-typed copy).
cp "${ALL_IN_ONE_CONF}" "${TMP}/all-in-one.conf"

cat >"${TMP}/probe.py" <<'PY'
"""Echo the uvicorn-resolved client and the proxy headers it received."""

from __future__ import annotations

import json


async def app(scope: dict, receive: object, send: object) -> None:  # type: ignore[type-arg]
    if scope["type"] != "http":
        return
    headers: dict[str, str] = {}
    for name, value in scope.get("headers", []):
        key = name.decode("latin-1").lower()
        decoded = value.decode("latin-1")
        headers[key] = f"{headers[key]},{decoded}" if key in headers else decoded
    client = scope.get("client")
    body = json.dumps(
        {
            "client": client[0] if client else None,
            "marker": headers.get("x-farna-bundled-proxy"),
            "x_forwarded_for": headers.get("x-forwarded-for"),
            "x_real_ip": headers.get("x-real-ip"),
        }
    ).encode()
    await send(  # type: ignore[misc]
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})  # type: ignore[misc]
PY

cat >"${TMP}/start.sh" <<'SH'
#!/bin/sh
set -eu
uvicorn probe:app --host 127.0.0.1 --port 8000 &
uvicorn_pid=$!
trap 'kill "${uvicorn_pid}" 2>/dev/null || true' EXIT
i=0
while [ "${i}" -lt 100 ]; do
    if curl -fsS -o /dev/null http://127.0.0.1:8000/ 2>/dev/null; then
        break
    fi
    i=$((i + 1))
    sleep 0.2
done
exec nginx -g 'daemon off;'
SH

cat >"${TMP}/Dockerfile" <<DOCKERFILE
FROM python:3.12-slim
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \\
    && apt-get install -y --no-install-recommends nginx curl \\
    && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled/default
RUN pip install --no-cache-dir uvicorn==${UVICORN_VERSION}
COPY all-in-one.conf /etc/nginx/conf.d/default.conf
COPY probe.py /probe.py
COPY start.sh /start.sh
RUN chmod +x /start.sh
EXPOSE 80
CMD ["/start.sh"]
DOCKERFILE

docker build -q -t "${IMAGE}" "${TMP}" >/dev/null || fail "failed to build the probe image" "see the docker build output above"

PORT="$(python3 - <<'PY'
import socket

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
PY
)"

docker run -d --rm --name "${CONTAINER}" -p "127.0.0.1:${PORT}:80" "${IMAGE}" >/dev/null || fail "failed to start the probe container"

# Wait for nginx to answer through the published port.
ready=0
for _ in $(seq 1 100); do
  if curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/api/probe" 2>/dev/null; then
    ready=1
    break
  fi
  sleep 0.2
done
[[ "${ready}" -eq 1 ]] || fail "the probe container never served /api/probe" "check docker logs ${CONTAINER}"

BUNDLED_BODY="$(curl -fsS "http://127.0.0.1:${PORT}/api/probe")"
SPOOF_BODY="$(curl -fsS \
  -H 'X-Farna-Bundled-Proxy: 0' \
  -H 'X-Forwarded-For: 198.51.100.9' \
  -H 'X-Real-IP: 198.51.100.9' \
  "http://127.0.0.1:${PORT}/api/probe")"

python3 - "${BUNDLED_BODY}" "${SPOOF_BODY}" <<'PY' || fail "transport check failed" "the assertion above names the wrong field"
import ipaddress
import json
import sys

bundled = json.loads(sys.argv[1])
spoof = json.loads(sys.argv[2])


def private_non_loopback(value: str | None) -> bool:
    if not value:
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return address.is_private and not address.is_loopback


client = bundled.get("client")
# The core FAR-3166 symptom: uvicorn's proxy-header rewrite makes the peer the
# forwarded client (the private docker-bridge gateway), NOT nginx's loopback.
if not private_non_loopback(client):
    raise SystemExit(f"uvicorn resolved client {client!r} is not a private non-loopback address - the proxy-header rewrite did not happen")
if bundled.get("marker") != "1":
    raise SystemExit(f"bundled marker is {bundled.get('marker')!r}, expected '1'")
if bundled.get("x_forwarded_for") != client:
    raise SystemExit(f"X-Forwarded-For {bundled.get('x_forwarded_for')!r} is not the single client hop {client!r}")
if bundled.get("x_real_ip") != client:
    raise SystemExit(f"X-Real-IP {bundled.get('x_real_ip')!r} is not the client {client!r}")
print(f"    bundled path: uvicorn client={client} marker={bundled.get('marker')}")

# A client-supplied marker/XFF must not survive: nginx overwrites the marker
# and appends the real address, so the chain is multi-entry and unspoofable.
if spoof.get("marker") != "1":
    raise SystemExit(f"spoofed marker was not overwritten by nginx: {spoof.get('marker')!r}")
if spoof.get("x_real_ip") != client:
    raise SystemExit(f"spoofed X-Real-IP was not overwritten by nginx: {spoof.get('x_real_ip')!r}")
chain = [entry.strip() for entry in (spoof.get("x_forwarded_for") or "").split(",") if entry.strip()]
if len(chain) != 2 or chain[-1] != client or chain[0] != "198.51.100.9":
    raise SystemExit(f"spoofed X-Forwarded-For did not become a two-entry chain [198.51.100.9, {client!r}]: {spoof.get('x_forwarded_for')!r}")
print(f"    spoof attempt: marker overwritten, X-Forwarded-For chain={spoof.get('x_forwarded_for')}")
PY
pass "real nginx -> real uvicorn reproduces the private-peer + marker shape, and the marker/XFF cannot be forged"
