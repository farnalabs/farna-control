# Farna Control — Caddy v2 Reverse Proxy

Standalone TLS termination for self-hosted environments (bare metal, single-VM,
staging, or any setup where you want Caddy handling HTTPS directly).

## Quick Start

```bash
# 1. Set environment variables (or edit Caddyfile placeholders)
export DOMAIN=farna-control.example.com
export ADMIN_EMAIL=ops@example.com
export BACKEND_HOST=localhost:8000
export FRONTEND_HOST=localhost:5173

# 2. Validate config
caddy validate --config Caddyfile

# 3. Start (foreground)
caddy run --config Caddyfile

# 4. Or start (daemon)
caddy start --config Caddyfile
```

## Routes

| Path                     | Upstream      | Purpose                        |
|--------------------------|---------------|--------------------------------|
| `/install.sh`            | Redirect (302)| Native installer entry point (default branch) |
| `/install.sh?version=X.Y.Z` | Redirect (302) | Native installer at release tag `bundle-vX.Y.Z` |
| `/healthz*`              | Backend:8000  | Liveness + readiness probes    |
| `/metrics`               | Backend:8000  | Prometheus metrics             |
| `/api/*`                 | Backend:8000  | REST API                       |
| `/scim`, `/scim/*`       | Backend:8000  | SCIM 2.0 provisioning (own `scim` rate-limit zone, 2MB body cap; bare `/scim` and the subtree both match; see Rate Limiting) |
| `/mcp*`                  | Backend:8000  | MCP SSE endpoint (no buffering)|
| `/ws*`                   | Backend:8000  | WebSocket (legacy prefix)      |
| `/api/v1/runs/*/ws`      | Backend:8000  | Run event streaming (WebSocket)|
| Everything else (`/`)    | Frontend:5173 | Vue.js SPA                     |

Caddy v2 handles WebSocket upgrades transparently — no extra config needed.

## Native installer entry point

`/install.sh` is served by this config as a redirect to the installer checked
into the Farna Control repository, so the download URL never depends on a raw
GitHub path in your docs:

```bash
# Stable: the installer on the default branch (main)
curl -fsSL https://<your-domain>/install.sh -o farna-control-install.sh
bash farna-control-install.sh

# Pinned: the installer script and bundle as they shipped in a release
curl -fsSL 'https://<your-domain>/install.sh?version=<X.Y.Z>' -o farna-control-install.sh
VERSION='bundle-v<X.Y.Z>' bash farna-control-install.sh
```

The pinned form maps `version=X.Y.Z` to the release tag `bundle-v<X.Y.Z>`, the
same convention the release pipeline creates and `scripts/install.sh` consumes.
For any given release, the release assets are the authority on which versions
exist; substitute the `X.Y.Z` you want for the `<X.Y.Z>` placeholder rather than
copying a version out of this page.
A `version` that is not `X.Y.Z` is refused with `400` rather than silently
falling back to the default branch. Download to a file and run it: the
installer verifies every download's sha256 before executing anything, and a
`curl ... | bash` pipe skips that check.

The rule is an exact-path match placed after the backend routes and before the
SPA catch-all, so it cannot shadow `/healthz`, `/api`, `/.well-known`, `/mcp`,
`/ws`, or the SPA.

## With Docker Compose

Add to your `docker-compose.yml`:

```yaml
caddy:
  image: caddy:2.10-alpine
  ports:
    - "80:80"
    - "443:443"
  volumes:
    - ./deploy/caddy/Caddyfile:/etc/caddy/Caddyfile
    - caddy_data:/data
    - caddy_config:/config
  environment:
    DOMAIN:        "farna-control.example.com"
    ADMIN_EMAIL:   "ops@example.com"
    BACKEND_HOST:  "backend:8000"
    FRONTEND_HOST: "frontend:5173"

volumes:
  caddy_data:
  caddy_config:
```

## Security Headers Applied

| Header                         | Value                                          |
|--------------------------------|------------------------------------------------|
| `Content-Security-Policy`      | `default-src 'self'` …                         |
| `Strict-Transport-Security`    | `max-age=31536000; includeSubDomains; preload` |
| `X-Frame-Options`              | `DENY`                                         |
| `X-Content-Type-Options`       | `nosniff`                                      |
| `Referrer-Policy`              | `strict-origin-when-cross-origin`              |
| `Permissions-Policy`           | No camera, mic, geolocation                    |
| `Server`                       | Removed (no banner)                            |

## Rate Limiting

Default: 100 requests per IP per minute across the API zone, and 3000 requests
per IP per minute (50/s average) across the dedicated `scim` zone. The Caddyfile
uses a sliding window (`events` / `window`), not a burst allowance. The
`rate_limit` directive requires Caddy v2.7+. Disable by removing the
`rate_limit` blocks for older versions.

**This Caddyfile requires Caddy v2.10+ overall.** The `/scim` handler caps
request bodies with `request_body { max_size 2MB }`, a subdirective that was
added in **Caddy 2.10.0** and is still marked **experimental** upstream (its
syntax may change in a future release). On a Caddy below 2.10 the whole
Caddyfile fails to load, so pin `caddy:2.10-alpine` (or newer) rather than a
floating `caddy:2-alpine` if your registry cache might serve an older 2.x. The
experimental `request_body` cap is the only v2.10 dependency; every other
directive here works on v2.7+.

## TLS

Caddy obtains Let's Encrypt certificates automatically on first request. No
cert-manager, no manual renewal. Set `ADMIN_EMAIL` for expiry notices.

For staging (to avoid LE rate limits during testing):

```caddy
tls {
    issuer acme {
        ca https://acme-staging-v02.api.letsencrypt.org/directory
    }
}
```

## Logging

JSON-structured logs rotate at 100 MB, keep 7 rotated files (720 hours).
Output path configurable via `LOG_FILE` env var (default:
`/var/log/caddy/modulo.access.log`).

## Verification

```bash
# Check TLS
curl -sI https://farna-control.example.com/healthz | grep -i strict-transport

# Check proxying works
curl -s https://farna-control.example.com/api/v1/me | head

# Check WebSocket upgrade (via run event stream)
python -c "
import asyncio, websockets
async def test():
    async with websockets.connect('wss://farna-control.example.com/api/v1/runs/00000000-0000-0000-0000-000000000000/ws?token=test') as ws:
        print(await ws.recv())
asyncio.run(test())
"
```

## Comparison: Caddy vs nginx

| Concern                      | This Caddyfile                | nginx                                |
|------------------------------|-------------------------------|--------------------------------------|
| TLS provisioning             | Automatic (Let's Encrypt)     | Manual cert + `ssl_certificate`      |
| WebSocket                    | Transparent (built-in)        | Explicit Upgrade header config       |
| Rate limiting                | Built-in (v2.7+)              | `limit_req` module                   |
| CSP / security headers       | Single `header` block         | Per-location `add_header` directives |
| State                        | File-based (JSON config)      | File-based (`nginx.conf`)            |
| Best for                     | Single-VM, staging, bare metal| Existing nginx deployments           |
