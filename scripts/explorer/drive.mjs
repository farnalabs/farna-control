#!/usr/bin/env node
/**
 * FAR-2707 - deterministic read-only Playwright driver for the nightly explorer.
 *
 * This is the driver that ships. It logs in ONCE with EXPLORER_EMAIL /
 * EXPLORER_PASSWORD, proves the session is read-only, visits every route in
 * configs/nightly-explorer.json, and clicks only the controls returned by
 * scripts/explorer/safety.py.
 *
 * The read-only guarantee is enforced in five independent places:
 *
 * 1. STARTUP: every configured route is validated against the safety deny list
 *    (`safety.py --check-routes`). A billing/integrations/admin route fails the
 *    run before the browser opens.
 * 2. AFTER LOGIN: `GET /api/v1/auth/me` must report the configured read-only
 *    role (viewer) AND `is_system_admin === false`. If either cannot be
 *    verified, the run fails closed.
 * 3. THE PLAN: only entries the policy returns under `click` are ever clicked;
 *    the accessible name is rebuilt from every source so an aria-label cannot
 *    hide destructive text. Denied entries are recorded as `skipped`.
 * 4. THE REQUEST GUARD: installed BEFORE login, every request whose method is
 *    not GET/HEAD/OPTIONS is aborted with `blockedbyclient` - except the exact
 *    auth endpoints the session needs and the one EXACT `<METHOD> <path>` pair
 *    declared under `guard.allowed_write_paths`: `PUT /api/v1/me/settings`, the
 *    signed-in user's own UI preference, which the app saves on route load.
 *    Every other non-GET stays aborted, and the declared write is matched on
 *    BOTH halves (a `POST` on that path and a `PUT` elsewhere are both
 *    blocked), on the target origin: a request to another host inherits no
 *    exemption whatever its pathname says. A mutation-shaped GET (admin API,
 *    SSO initiation, a destructive path segment) is aborted too, unless the
 *    path is an EXACT entry of the declared GET allowlist (a public read such
 *    as `/api/v1/admin/tiers` that the login page performs before
 *    authentication). Each abort is an error
 *    record and fails the run. Service workers are blocked and WebSockets are
 *    denied; both fail closed, so a Playwright that cannot enforce either
 *    refuses to crawl instead of crawling without the guarantee.
 * 5. EVERY NAVIGATION: after each goto/click the URL is re-read. A denied
 *    marker (decoded by the policy, so percent-encoding cannot hide it), a
 *    bounce to /login, or a path outside the crawl allowlist is an error record
 *    and fails the run. The crawl allowlist is the configured routes UNION the
 *    routes discovered from the signed-in app shell's navigation, and every
 *    route covers its dynamic descendants (`/runs` allows `/runs/<id>`); the
 *    denied-marker check runs first, so `/variants/compare/../../admin` stays
 *    denied and a discovered link can never open a path around the deny list.
 *
 * The crawl is what the viewer can see. The configured routes are a SEED (a
 * surface the navigation does not link, such as a settings page behind a menu
 * button), and the same-origin navigation links are discovered after login. A
 * route the app serves a viewer by redirecting it to another allowed route
 * (access control, e.g. `/risk-assessment` -> `/`) is recorded as a driver
 * skip, never as a failure; a bounce to /login, a denied marker or a landing
 * outside the crawl set is still fatal.
 *
 * Nothing captured is ever discarded. Whatever is pending is flushed for the
 * step it belongs to - the login step included - and a captured error whose
 * screenshot could not be written fails the run instead of being emitted as a
 * schema-invalid record that the intake would reject into an all-clear.
 *
 * It captures console errors, page errors, failed requests (>= 400), visible
 * error toasts/banners and blank/error pages, masks password/api-key inputs,
 * and writes redacted raw JSONL: run_id, build_sha, environment, route,
 * action, selector, step, timestamp, error_signature, screenshot, console,
 * network, kind.
 *
 * Exit codes: 0 = crawl completed; 2 = configuration, Playwright, login,
 * read-only verification or safety failure (a crawl that could not start, or
 * that broke the read-only contract, is never reported as clean).
 */

import { execFileSync } from 'node:child_process'
import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = resolve(HERE, '..', '..')
const FRONTEND_DIR = join(REPO_ROOT, 'frontend')
const SAFETY_SCRIPT = join(HERE, 'safety.py')

const CONTROL_SELECTOR = 'a[href], button, [role="button"], [role="tab"], [role="menuitem"], summary'
const DEFAULT_ERROR_SELECTORS = ['[role="alert"]', '[data-testid*="error"]', '[data-testid*="toast"]']

/**
 * The evidence schema version this driver emits. ``scripts/explorer/evidence.py``
 * owns the authoritative ``SCHEMA_VERSION``: ``main.py`` passes it down through
 * ``--schema-version`` on every production invocation, and
 * ``test_explorer_evidence.py`` pins this default to the Python constant so the
 * two cannot drift. The default exists only for a direct invocation (the runtime
 * proof and local runs).
 */
export const SCHEMA_VERSION = 2

/** The only non-GET requests the read-only session may ever make. */
export const AUTH_POST_PATHS = Object.freeze(['/api/v1/auth/login', '/api/v1/auth/refresh'])

/**
 * The org-slug submit resolves through a GET navigation to ``/login/:slug`` and
 * a GET to ``/api/v1/auth/org-login/:slug``. Both are already safe-method
 * requests, but the endpoint is allowlisted explicitly so a POST-shaped variant
 * can never be introduced without this guard noticing.
 */
export const AUTH_POST_PREFIXES = Object.freeze(['/api/v1/auth/org-login/'])

/**
 * Mutation-shaped GETs the login flow legitimately needs, matched by EXACT
 * canonical path - never a prefix, so `/api/v1/admin/users` stays denied.
 *
 * The login page reads `GET /api/v1/admin/tiers` (the public tiers/pricing
 * read) BEFORE authentication, so the admin-API prefix deny would otherwise
 * abort every run at the login step. `configs/nightly-explorer.json` declares
 * the same list under `guard.allowed_get_paths`, which is what the guard
 * consults; this constant is the fail-safe default when a config omits it, the
 * same contract `AUTH_POST_PATHS` has with `guard.allowed_post_paths`.
 */
export const ALLOWED_GET_PATHS = Object.freeze(['/api/v1/admin/tiers'])

/**
 * The ONE non-safe-method request beyond the auth endpoints that the shipped
 * config declares, written as an exact ``<METHOD> <path>`` pair and matched on
 * BOTH halves.
 *
 * The app saves the signed-in user's OWN UI preference on route load with
 * `PUT /api/v1/me/settings`. That is the viewer's own preference - not org
 * data, not another user's, and no resource is created or changed - but the
 * guard would otherwise abort it and no page could ever be crawled. Every
 * other non-GET/HEAD/OPTIONS request stays aborted. This constant is the
 * canonical pair the shipped ``configs/nightly-explorer.json`` declares under
 * ``guard.allowed_write_paths``. It is NOT an implicit default: a config that
 * omits the key resolves to an EMPTY write allowlist (fail closed - see
 * ``resolveAllowedWritePaths``), so a missing declaration can never widen the
 * guard.
 */
export const ALLOWED_WRITE_PATHS = Object.freeze(['PUT /api/v1/me/settings'])

/** Methods the request guard lets through untouched. */
export const SAFE_METHODS = Object.freeze(['GET', 'HEAD', 'OPTIONS'])

/**
 * Methods a declared write allowlist entry may name. Anything else is a
 * malformed entry and fails the run at load - the guard must never read an
 * unknown method as "close enough".
 */
export const WRITE_METHODS = Object.freeze(['GET', 'HEAD', 'OPTIONS', 'POST', 'PUT', 'PATCH', 'DELETE'])

/**
 * Where the frontend keeps the access token (`frontend/src/lib/api/auth.ts`).
 * The read-only probe has to read it from the page: `page.request` shares the
 * context's cookies but never script-visible storage, so without this header
 * `/api/v1/auth/me` answers 401.
 */
export const ACCESS_TOKEN_STORAGE_KEY = 'modulo_access_token'

/**
 * Why a stored access token cannot be used as a Bearer credential, or '' when
 * it can. Fails closed: an absent, blank, whitespace-bearing or non-token
 * value is refused rather than sent. The backend mints base64url JWTs, so the
 * accepted character set covers `header.payload.signature` and token68.
 */
export function accessTokenProblem(value) {
  if (typeof value !== 'string') return 'absent'
  const token = value.trim()
  if (token === '') return 'absent'
  if (/\s/.test(token)) return 'contains whitespace'
  if (!/^[A-Za-z0-9._~+/=-]+$/.test(token)) return 'invalid characters'
  return ''
}

/**
 * Browser-cancelled request failures. A navigation that wins the race cancels
 * whatever was still in flight (the login POST is the common case), and the
 * server never answered: that is not a defect. Every other request failure
 * (a refusal, a reset, a DNS failure) is still captured.
 */
export const CANCELED_REQUEST_ERRORS = Object.freeze(['net::ERR_ABORTED'])

/** True when ``errorText`` names a browser cancellation rather than a failure. */
export function isCanceledRequestFailure(errorText) {
  return CANCELED_REQUEST_ERRORS.includes(String(errorText || ''))
}

/** The keys `controlKey` reads. `safety.py --plan` must emit every one. */
export const CONTROL_KEY_FIELDS = Object.freeze(['tag', 'role', 'label', 'href'])

/** Name sources, in the same order safety.accessible_name concatenates them. */
export const NAME_SOURCES = Object.freeze(['aria_label', 'inner_text', 'title', 'img_alt', 'svg_title', 'value'])

const QUERY_SECRET = /([?&](?:token|access_token|refresh_token|id_token|api_key|apikey|key|secret|password|passwd|code|session|sessionid|jwt|signature|sig)=)[^&#\s"']+/gi
const QUERY_PAIR = /([?&])([A-Za-z0-9_.-]{1,60})=([^&#\s"']*)/g
const JSON_PAIR = /"([A-Za-z0-9_.-]{1,80})"\s*:\s*("(?:[^"\\]|\\.)*"|[^,}\]]+)/g
const ASSIGN_SECRET = /\b([a-z_][a-z0-9_.-]{0,60})\s*[:=]\s*(["']?)[^\s&,;}\]]+/gi
const SECRET_KEYS = new Set([
  'token',
  'tokens',
  'secret',
  'secrets',
  'password',
  'passwd',
  'session',
  'sessionid',
  'jwt',
  'sig',
  'signature',
  'credential',
  'credentials',
  'key',
  'keys',
  'apikey',
  'apikeys',
  'authorization',
  'cookie',
  'cookies',
  'auth',
])
const SECRET_SUFFIXES = /(token|secret|password|passwd|credential|session|jwt|signature|apikey|accesskey|secretkey)$/
const AUTH_HEADER = /\b(authorization|proxy-authorization|x-api-key|x-auth-token)\s*:\s*[^\r\n]+/gi
const COOKIE_HEADER = /\b(set-cookie|cookie)\s*:\s*[^\r\n]+/gi
const USERINFO = /\b(https?:\/\/)[^/\s:@]+:[^/\s@]+@/gi
const BEARER = /\bBearer\s+[a-z0-9._~+/=-]+/gi
const JWT = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g
const PATH_TOKEN = /(\/(?:reset|invite|verify|accept)\/)[^/?#\s"']+/gi

function camelParts(key) {
  return String(key)
    .replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .split(/[^A-Za-z0-9]+/)
    .filter(Boolean)
    .map((part) => part.toLowerCase())
}

/** True when a key names a credential in any casing (accessToken, X-Api-Key). */
export function isSecretKey(key) {
  const parts = camelParts(key)
  if (parts.length === 0) return false
  if (parts.some((part) => SECRET_KEYS.has(part))) return true
  const joined = parts.join('')
  return joined.length > 8 && SECRET_SUFFIXES.test(joined)
}

function redactJsonPairs(text) {
  return text.replace(JSON_PAIR, (match, key) => (isSecretKey(key) ? `"${key}": "[REDACTED]"` : match))
}

function redactAssignments(text) {
  return text.replace(ASSIGN_SECRET, (match, key) => (isSecretKey(key) ? `${key}=[REDACTED]` : match))
}

function redactQueryPairs(text) {
  return text.replace(QUERY_PAIR, (match, separator, key) => (isSecretKey(key) ? `${separator}${key}=[REDACTED]` : match))
}

/** Redact credentials and tokenised parameters from arbitrary text. */
export function redactText(value) {
  if (!value) return ''
  return redactAssignments(
    redactQueryPairs(
      redactJsonPairs(
        String(value)
          .replace(AUTH_HEADER, (match) => `${match.split(':')[0]}: [REDACTED]`)
          .replace(COOKIE_HEADER, (match) => `${match.split(':')[0]}: [REDACTED]`)
          .replace(USERINFO, '$1[REDACTED]@')
          .replace(BEARER, 'Bearer [REDACTED]')
          .replace(JWT, '[REDACTED_JWT]')
          .replace(PATH_TOKEN, '$1[REDACTED]')
          .replace(QUERY_SECRET, '$1[REDACTED]'),
      ),
    ),
  )
}

/** Redact a URL while keeping its path (the useful part of network evidence). */
export function redactUrl(value) {
  return redactText(value)
}

/** Build the accessible name exactly as safety.accessible_name does. */
export function accessibleName(control) {
  const seen = new Set()
  const parts = []
  for (const field of NAME_SOURCES) {
    const value = control && typeof control[field] === 'string' ? control[field] : ''
    const cleaned = value.replace(/\s+/g, ' ').trim()
    if (cleaned && !seen.has(cleaned)) {
      seen.add(cleaned)
      parts.push(cleaned)
    }
  }
  return parts.join(' ')
}

class RunFailed extends Error {}

function parseArgs(argv) {
  const args = {
    config: 'configs/nightly-explorer.json',
    out: null,
    screenshots: null,
    runId: process.env.EXPLORER_RUN_ID || `local-${Date.now()}`,
    buildSha: process.env.BUILD_SHA || process.env.GITHUB_SHA || 'unknown',
    environment: process.env.EXPLORER_ENVIRONMENT || 'control.farna.dev',
    baseUrl: process.env.EXPLORER_BASE_URL || '',
    maxActions: null,
    listRoutes: false,
    schemaVersion: SCHEMA_VERSION,
  }
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index]
    const next = () => {
      index += 1
      if (index >= argv.length) throw new Error(`${token} requires a value`)
      return argv[index]
    }
    switch (token) {
      case '--config': args.config = next(); break
      case '--out': args.out = next(); break
      case '--screenshots': args.screenshots = next(); break
      case '--run-id': args.runId = next(); break
      case '--build-sha': args.buildSha = next(); break
      case '--environment': args.environment = next(); break
      case '--base-url': args.baseUrl = next(); break
      case '--max-actions': args.maxActions = Number.parseInt(next(), 10); break
      case '--schema-version': args.schemaVersion = Number.parseInt(next(), 10); break
      case '--list-routes': args.listRoutes = true; break
      default: throw new Error(`unknown argument: ${token}`)
    }
  }
  if (!Number.isInteger(args.schemaVersion) || args.schemaVersion < 1) {
    throw new Error(`--schema-version must be a positive integer, got ${args.schemaVersion}`)
  }
  return args
}

/**
 * Validate a config-declared GET allowlist. Every entry must be an exact
 * absolute path: the guard matches it EXACTLY, so a wildcard would silently
 * never match (and must never be read as an invitation to prefix matching).
 */
function validateAllowedGetPaths(value) {
  if (value === undefined) return
  if (!Array.isArray(value)) throw new Error('config.guard.allowed_get_paths must be an array of exact paths')
  for (const entry of value) {
    const usable =
      typeof entry === 'string' &&
      entry.startsWith('/') &&
      !entry.includes('*') &&
      !entry.includes('..') &&
      !/\s/.test(entry)
    if (!usable) {
      throw new Error(
        `config.guard.allowed_get_paths entries must be absolute paths with no wildcard or dot-segment: ${JSON.stringify(entry)}`,
      )
    }
  }
}

/**
 * Validate a config-declared write allowlist at load. Every entry must be an
 * exact ``<METHOD> <absolute path>`` pair the guard can match on both halves;
 * a malformed entry fails the run before the browser opens rather than being
 * skipped (which would silently change what the guard aborts).
 */
function validateAllowedWritePaths(value) {
  if (value === undefined) return
  if (!Array.isArray(value)) {
    throw new TypeError('config.guard.allowed_write_paths must be an array of "<METHOD> <path>" entries')
  }
  for (const entry of value) {
    if (parseAllowedWritePath(entry) === null) {
      throw new Error(
        `config.guard.allowed_write_paths entries must be "<METHOD> <absolute path>" with a method in ` +
          `${WRITE_METHODS.join('/')} and no wildcard or dot-segment: ${JSON.stringify(entry)}`,
      )
    }
  }
}

function loadConfig(path) {
  const config = JSON.parse(readFileSync(path, 'utf8'))
  if (!config.target || typeof config.target.base_url !== 'string') throw new Error('config.target.base_url is required')
  if (!Array.isArray(config.routes) || config.routes.length === 0) throw new Error('config.routes must be a non-empty array')
  validateAllowedGetPaths(config.guard?.allowed_get_paths)
  validateAllowedWritePaths(config.guard?.allowed_write_paths)
  return config
}

function loadPlaywright() {
  // Use the frontend's existing @playwright/test dependency (it re-exports
  // chromium). pnpm only links the direct dependency, so requiring 'playwright'
  // by name fails even though it is in the store.
  const requireFromFrontend = createRequire(join(FRONTEND_DIR, 'package.json'))
  try {
    return requireFromFrontend('@playwright/test')
  } catch (firstError) {
    try {
      return requireFromFrontend('playwright')
    } catch {
      throw new Error(
        `@playwright/test is not installed for frontend/: run "pnpm --dir frontend install --frozen-lockfile" then ` +
          `"pnpm --dir frontend exec playwright install chromium". Underlying error: ${firstError.message}`,
      )
    }
  }
}

function pythonBinary() {
  return process.env.EXPLORER_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
}

function safetyCli(args, payload) {
  const output = execFileSync(pythonBinary(), [SAFETY_SCRIPT, ...args], {
    input: payload === undefined ? undefined : JSON.stringify(payload),
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
  })
  return JSON.parse(output)
}

/** Ask safety.py to split candidates into click / skipped. Never re-implemented here. */
export function safetyPlan(route, controls) {
  return safetyCli(['--plan'], { route, controls })
}

/** Fetch the policy as data (deny markers, name sources, ...). */
export function safetyPolicy() {
  return safetyCli(['--describe'])
}

/** Validate configured routes at startup. Returns the violations. */
export function checkRoutes(routes) {
  return safetyCli(['--check-routes'], { routes }).violations || []
}

/**
 * Strip every trailing run of ``char`` in one pass, without a regex.
 *
 * ``/x+$/`` backtracks one character at a time when the run does not reach the
 * end of the string, which is super-linear on a long run (S8786). Walking back
 * from the end is the same transform with no backtracking at all.
 */
function stripTrailingRuns(value, char) {
  const text = String(value)
  let end = text.length
  while (end > 0 && text[end - 1] === char) end -= 1
  return text.slice(0, end)
}

function slug(value) {
  const collapsed = String(value || 'route')
    .replace(/^\//, '')
    .replace(/[^a-zA-Z0-9]+/g, '-')
  // The collapse above turns every run of non-alphanumerics into ONE '-', so at
  // most one dash can sit at either edge. Trimming exactly that is identical to
  // the old /^-+|-+$/g and keeps the backtracking quantifier out (S8786).
  return collapsed.replace(/^-/, '').replace(/-$/, '').slice(0, 60) || 'root'
}

function normalisePath(value) {
  const trimmed = stripTrailingRuns(value || '/', '/')
  return trimmed === '' ? '/' : trimmed
}

/**
 * True when ``path`` is a configured route or a dynamic descendant of one.
 *
 * A route allowlist of exact paths would abort the whole run on a legitimate
 * link to a sub-route - ``/runs`` links to ``/runs/<id>``, ``/variants/compare``
 * to ``/variants/compare/<id>`` - so a descendant counts as on-route. ``/`` is
 * exact-only: every path descends from it, so treating it as a prefix would
 * allow the whole app. The denied-marker check in ``assertLocation`` runs
 * BEFORE this one, so an escape such as ``/variants/compare/../../admin``
 * resolves to ``/admin`` and is rejected there.
 */
export function isOnAllowedRoute(path, allowedPaths) {
  const target = stripTrailingSlash(canonicalPath(path))
  for (const candidate of allowedPaths || []) {
    if (candidate === undefined || candidate === null || candidate === '') continue
    const base = stripTrailingSlash(canonicalPath(candidate))
    if (!base) continue
    if (target === base) return true
    if (base !== '/' && target.startsWith(`${base}/`)) return true
  }
  return false
}

function stripTrailingSlash(value) {
  return normalisePath(value)
}

/**
 * Every root-relative link anywhere in the rendered app shell. The shell does
 * not consistently mark its navigation with ``<nav>``/``<aside>``/
 * ``role="navigation"`` (a sidebar can be a plain list or a component wrapper),
 * so restricting discovery to those containers found nothing on the real app
 * and the crawl silently fell back to the configured seed alone. Only
 * root-relative hrefs are taken from the DOM; a protocol-relative `//host/x`
 * starts with `/` too, so the origin is checked again after resolution - the
 * selector is never the only guard.
 */
export const NAV_LINK_SELECTOR = 'a[href^="/"]'

/**
 * Hard cap on discovered routes. The crawl is a nightly smoke walk, not a
 * spider: a shell with a hundred links must not turn one run into a hundred
 * page loads. The cap is applied AFTER every rejection, so a denied link never
 * consumes a slot.
 */
export const MAX_DISCOVERED_ROUTES = 40

/**
 * Every verdict the policy gives for one path - the denied route marker, the
 * session/SSO href marker and the mutation-shaped-GET reason - in a single
 * spawn. Discovery asks this and drops a path on ANY of them, so a nav link to
 * `/admin`, `/logout` or `/api/v1/admin/users` never becomes a crawl route.
 */
function pathVerdict(path) {
  const result = safetyCli(['--check-path'], { path })
  return {
    marker: result.marker || null,
    hrefReason: result.href_reason || null,
    mutationGetReason: result.mutation_get_reason || null,
  }
}

/**
 * The synthetic same-origin base used only to resolve relative hrefs and to
 * compare origins when a caller supplies no real base URL. `.invalid` is a
 * reserved TLD that never resolves, so this placeholder is never fetched.
 */
const PLACEHOLDER_ORIGIN = 'https://explorer.invalid'

/**
 * Resolve a caller's base URL to an origin, or null when it is empty/invalid.
 * The placeholder base keeps a relative `baseUrl` parseable without a real host.
 */
function resolveOrigin(baseUrl) {
  try {
    return new URL(String(baseUrl || ''), PLACEHOLDER_ORIGIN).origin
  } catch {
    return null
  }
}

/**
 * True when ``url`` belongs to the target origin derived from ``baseUrl``.
 *
 * ``assertLocation`` compares paths; without an origin check a redirect to
 * another host could land on an allowed-looking path while leaving the app.
 * An empty/unparseable base URL yields the placeholder origin, which is also
 * what a relative crawl URL resolves against, so the comparison stays
 * meaningful. A ``url`` that cannot be parsed is never the target origin.
 */
export function isTargetOrigin(url, baseUrl) {
  const target = resolveOrigin(baseUrl)
  if (!target) return true
  try {
    return new URL(String(url)).origin === target
  } catch {
    return false
  }
}

/**
 * Resolve one raw nav href to a same-origin path, or null when it is not a
 * crawlable same-origin path. Protocol-relative `//host/x` and backslash
 * escapes are dropped even though they begin with `/`.
 */
function crawlPathForHref(raw, origin) {
  if (typeof raw !== 'string') return null
  const href = raw.trim()
  if (!href.startsWith('/') || href.includes('\\')) return null
  let url
  try {
    url = new URL(href, origin ? `${origin}/` : `${PLACEHOLDER_ORIGIN}/`)
  } catch {
    return null
  }
  if (origin !== null && url.origin !== origin) return null
  const path = stripTrailingSlash(url.pathname)
  if (!path.startsWith('/')) return null
  return path
}

/**
 * Resolve a raw href to its canonical crawl candidate, rejecting the API
 * namespace up front. Returns null when the href is not crawlable.
 */
function crawlCandidateForHref(raw, origin) {
  const path = crawlPathForHref(raw, origin)
  if (path === null) return null
  const canonical = canonicalPath(path)
  if (canonical.startsWith('/api/')) return null
  return { path, key: stripTrailingSlash(canonical) }
}

function isExcludedPath(key, excluded) {
  return excluded.some((base) => (base === '/' ? key === '/' : key === base || key.startsWith(`${base}/`)))
}

function verdictBlocksDiscovery(verdict = {}) {
  return Boolean(verdict.marker || verdict.hrefReason || verdict.mutationGetReason)
}

function excludedPathPrefixes(excludePaths) {
  return (excludePaths || [])
    .filter((entry) => typeof entry === 'string' && entry)
    .map((entry) => stripTrailingSlash(canonicalPath(entry)))
}

/**
 * Turn the shell's raw nav hrefs into crawlable routes.
 *
 * Kept pure (the policy is injected) so the proof pins every rejection without
 * a browser: an external origin, a protocol-relative or backslash href, the
 * login page, a mutation-shaped API path, a denied route marker, a session/SSO
 * href and a destructive action all drop out. What survives is deduped on its
 * canonical form (`/runs` and `/runs/` are one route), order-preserving and
 * capped.
 */
export function normaliseDiscoveredRoutes(
  hrefs,
  { baseUrl = '', excludePaths = [], limit = MAX_DISCOVERED_ROUTES, checkPath = pathVerdict } = {},
) {
  const origin = resolveOrigin(baseUrl)
  const excluded = excludedPathPrefixes(excludePaths)
  const seen = new Set()
  const routes = []
  for (const raw of hrefs || []) {
    const candidate = crawlCandidateForHref(raw, origin)
    if (candidate === null) continue
    if (isExcludedPath(candidate.key, excluded)) continue
    if (verdictBlocksDiscovery(checkPath(candidate.path))) continue
    if (seen.has(candidate.key)) continue
    seen.add(candidate.key)
    routes.push(candidate.path)
    if (routes.length >= limit) break
  }
  return routes
}

/**
 * Read the signed-in app shell's same-origin navigation. Read-only: it reads
 * href attributes and never clicks. It returns [] when the shell exposes no
 * navigation or the read itself fails - the configured seed is then the whole
 * crawl, which is still a complete, guarded crawl and is recorded as
 * `discovered routes (0)` in the evidence.
 */
export async function discoverNavigation(
  page,
  { baseUrl = '', excludePaths = [], limit = MAX_DISCOVERED_ROUTES, settleMs = 0 } = {},
) {
  // The shell renders its navigation asynchronously after login; give it the
  // same settle budget a route visit gets so a slow paint is not read as "no
  // navigation".
  if (settleMs > 0) await page.waitForTimeout(settleMs)
  let hrefs = []
  try {
    hrefs = await page.$$eval(NAV_LINK_SELECTOR, (nodes) => nodes.map((node) => node.getAttribute('href') || ''))
  } catch {
    return []
  }
  return normaliseDiscoveredRoutes(hrefs, { baseUrl, excludePaths, limit })
}

/**
 * The crawl list: the configured routes first - the config is a seed for
 * surfaces the navigation does not link - then the discovered routes in
 * discovery order, deduped on the canonical path so a nav link that duplicates
 * a configured route is crawled (and reported) once.
 */
export function mergeCrawlRoutes(configuredRoutes, discoveredPaths) {
  const routes = []
  const seen = new Set()
  const add = (route) => {
    const key = stripTrailingSlash(canonicalPath(route.path))
    if (seen.has(key)) return
    seen.add(key)
    routes.push(route)
  }
  for (const route of configuredRoutes || []) {
    if (route && typeof route.path === 'string' && route.path) add(route)
  }
  for (const path of discoveredPaths || []) {
    if (typeof path !== 'string' || !path) continue
    add({ name: `discovered-${slug(path)}`, path, minimum_role: 'viewer', discovered: true })
  }
  return routes
}

/** The paths a post-click navigation may land on: configured plus discovered. */
export function allowedRoutePaths(routes) {
  const paths = []
  const seen = new Set()
  for (const route of routes || []) {
    if (!route || typeof route.path !== 'string' || !route.path) continue
    const key = stripTrailingSlash(canonicalPath(route.path))
    if (seen.has(key)) continue
    seen.add(key)
    paths.push(route.path)
  }
  return paths
}

function makeContext(args, outPath, screenshotDir) {
  let step = 0
  let token = 0
  return {
    args,
    outPath,
    screenshotDir,
    pending: [],
    allowedWrites: [],
    violations: [],
    planAllowed: 0,
    clicksPerformed: 0,
    currentIgnore: [],
    lastRoute: null,
    nextStep() {
      step += 1
      return step
    },
    uniqueToken() {
      token += 1
      return `explorer-target-${token}`
    },
    emit(record) {
      appendFileSync(outPath, `${JSON.stringify(record)}\n`)
    },
  }
}

export function buildRecord(
  ctx,
  { kind, route, action, selector, signature, screenshot = '', consoleExcerpt = '', networkExcerpt = '', skippedBy = '', discoveredRoutes = null },
) {
  const record = {
    schema_version: ctx.args.schemaVersion,
    run_id: ctx.args.runId,
    build_sha: ctx.args.buildSha,
    environment: ctx.args.environment,
    // The route is the URL the crawler visited. A discovered navigation link
    // such as /verify/<token> or /accept/<token> carries a one-time token, so
    // the route is redacted exactly like the selector/console/network excerpts
    // (the Python intake redacts it again as the second pass).
    route: redactText(route),
    action,
    selector: redactText(selector),
    step: ctx.nextStep(),
    timestamp: new Date().toISOString(),
    error_signature: redactText(signature),
    screenshot,
    console: redactText(consoleExcerpt),
    network: redactText(networkExcerpt),
    kind,
  }
  if (kind === 'skipped') record.skipped_by = skippedBy === 'driver' ? 'driver' : 'policy'
  // The discovery record names the routes read from the app shell, so the run
  // evidence states exactly what was crawled beyond the configured seed.
  if (Array.isArray(discoveredRoutes)) record.discovered_routes = discoveredRoutes.map((entry) => redactText(String(entry)))
  return record
}

function isIgnoredUrl(url, config) {
  const patterns = config?.crawl?.ignore_url_patterns || []
  const lower = String(url).toLowerCase()
  return patterns.some((pattern) => lower.includes(String(pattern).toLowerCase()))
}

/**
 * Percent-decode and dot-normalise a URL path so an encoded route cannot slip
 * past the guard. The server decodes exactly once, so decoding until stable
 * makes the driver look at the path the server will resolve.
 */
export function canonicalPath(value) {
  let decoded = String(value || '/')
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const next = decodeURIComponent(decoded)
      if (next === decoded) break
      decoded = next
    } catch {
      break
    }
  }
  try {
    return new URL(decoded, 'http://explorer.invalid').pathname.toLowerCase()  // NOSONAR javascript:S5332 - dummy base origin used only to parse a path; nothing is fetched
  } catch {
    return decoded.toLowerCase()
  }
}

/** The GET allowlist the guard must consult for ``config``. */
export function resolveAllowedGetPaths(config) {
  const declared = config?.guard?.allowed_get_paths
  return Array.isArray(declared) ? declared : ALLOWED_GET_PATHS
}

/**
 * True when ``path`` is an EXACT member of the declared GET allowlist.
 *
 * Both sides go through ``canonicalPath`` (decode-until-stable, dot-normalise,
 * lower-case) and a trailing slash is ignored, so the exemption is decided on
 * the same normalised form the deny checks use. Nothing else is equivalent: a
 * longer path under an allowlisted one is NOT allowed, and the deny list keeps
 * every other path.
 */
export function isAllowedGetPath(path, allowedGetPaths) {
  const target = stripTrailingSlash(canonicalPath(path))
  for (const allowed of allowedGetPaths || []) {
    if (allowed === undefined || allowed === null || allowed === '') continue
    if (stripTrailingSlash(canonicalPath(allowed)) === target) return true
  }
  return false
}

/**
 * Parse one declared write allowlist entry, or return ``null`` when it is not
 * an exact ``<METHOD> <absolute path>`` pair.
 *
 * The guard matches BOTH halves exactly, so anything a looser reading could
 * widen - a method outside ``WRITE_METHODS``, a relative path, a wildcard, a
 * dot-segment or stray whitespace - is refused here rather than matched
 * somewhere downstream. A ``null`` also never matches, so a malformed entry can
 * only ever fail closed.
 */
export function parseAllowedWritePath(entry) {
  if (typeof entry !== 'string') return null
  const parts = entry.split(' ')
  if (parts.length !== 2) return null
  const [method, path] = parts
  if (!WRITE_METHODS.includes(method)) return null
  if (!path.startsWith('/')) return null
  if (path.includes('*')) return null
  if (path.includes('..')) return null
  if (/\s/.test(path)) return null
  return { method, path }
}

/**
 * The write allowlist the guard must consult for ``config``.
 *
 * FAIL CLOSED: a config that omits ``guard.allowed_write_paths`` resolves to an
 * EMPTY list, so the guard aborts every non-GET/HEAD/OPTIONS request. The
 * declaration must be explicit in the config; there is no implicit default
 * that could silently widen the guard. (``ALLOWED_WRITE_PATHS`` documents the
 * pair the shipped config declares; it is not a fallback.)
 */
export function resolveAllowedWritePaths(config) {
  const declared = config?.guard?.allowed_write_paths
  return Array.isArray(declared) ? declared : []
}

/**
 * True when ``method`` + ``path`` is an EXACT member of the declared write
 * allowlist. The method must match case-insensitively (it is upper-cased on
 * both sides) and the path is compared through ``canonicalPath`` with a
 * trailing slash ignored - the same normalised form the deny checks use.
 * Neither half alone is enough: ``POST /api/v1/me/settings`` and
 * ``PUT /api/v1/runs/x`` are both still denied.
 */
export function isAllowedWritePath(method, path, allowedWritePaths) {
  const wantedMethod = String(method || '').toUpperCase()
  const wantedPath = stripTrailingSlash(canonicalPath(path))
  for (const entry of allowedWritePaths || []) {
    const parsed = parseAllowedWritePath(entry)
    if (!parsed) continue
    if (parsed.method !== wantedMethod) continue
    if (stripTrailingSlash(canonicalPath(parsed.path)) === wantedPath) return true
  }
  return false
}

/**
 * Irregular verb inflections the suffix rules cannot derive. Kept in step with
 * ``scripts/explorer/safety.py::_IRREGULAR_FORMS`` so the JS write gate and the
 * Python GET predicate agree on what a destructive verb is.
 */
const IRREGULAR_VERB_FORMS = Object.freeze({
  run: ['running', 'rerun', 'ran'],
  send: ['sent', 'sending'],
  submit: ['submitted', 'submitting', 'submission'],
  apply: ['applied', 'applies', 'applying'],
  retry: ['retried', 'retries', 'retrying'],
  reset: ['resetting'],
  stop: ['stopped', 'stopping'],
  purge: ['purged', 'purging'],
  wipe: ['wiped', 'wiping'],
  clear: ['cleared', 'clearing'],
  promote: ['promoted', 'promoting'],
  terminate: ['terminated', 'terminating'],
  deactivate: ['deactivated', 'deactivating'],
  rollback: ['rolledback'],
})

/** Every inflected form of ``verb`` (the same set ``safety._verb_forms`` builds). */
function verbForms(verb) {
  const forms = new Set([verb, `${verb}s`, `${verb}es`, `${verb}d`, `${verb}ed`])
  const stem = verb.endsWith('e') ? verb.slice(0, -1) : verb
  forms.add(`${stem}ing`)
  for (const irregular of IRREGULAR_VERB_FORMS[verb] || []) forms.add(irregular)
  return forms
}

/**
 * The inflected destructive verb in an API path, or ``null``.
 *
 * The exact base-form segment check used for GETs deliberately leaves the
 * plural resource collection alone (``/api/v1/runs`` and ``/api/v1/runs/<id>``
 * are normal reads). A NON-safe request has no such excuse: a declared write to
 * ``/api/v1/runs/x`` is a mutation on the ``run`` resource, and its ``runs``
 * segment is the plural of the denied verb ``run``. The write gate must refuse
 * it even though it is not a base-form segment.
 */
function apiVerbSegmentReason(path, policy) {
  const formToVerb = new Map()
  for (const verb of policy?.denied_verbs || []) {
    const base = String(verb).toLowerCase()
    for (const form of verbForms(base)) {
      if (!formToVerb.has(form)) formToVerb.set(form, base)
    }
  }
  for (const segment of canonicalPath(path).split('/')) {
    const compact = segment.replace(/[^a-z0-9]+/g, '')
    const verb = compact ? formToVerb.get(compact) : undefined
    if (verb) return verb
  }
  return null
}

/**
 * The policy-declared mutation-shaped GET deny (see safety.DENIED_GET_PREFIXES).
 *
 * ``allowedGetPaths`` is the config-declared exemption list. It only lifts a
 * denied PREFIX: a destructive path segment still denies the request, so the
 * deny list is never narrowed by declaring an allowed path.
 *
 * ``options.method`` defaults to GET. For a non-safe method the check is
 * stricter: an API path whose segment is an INFLECTED destructive verb (the
 * plural ``runs`` in ``/api/v1/runs/x``) is denied too, because that check is
 * what stops a declared write allowlist entry from smuggling a mutation onto a
 * destructive API path. The exact base-form check alone only matches the
 * singular (``run``), which would let ``PUT /api/v1/runs/x`` through.
 */
export function mutationGetReason(path, policy, allowedGetPaths = [], { method = 'GET' } = {}) {
  const canonical = canonicalPath(path)
  const allowed = isAllowedGetPath(canonical, allowedGetPaths)
  for (const prefix of policy?.denied_get_prefixes || []) {
    if (!canonical.startsWith(String(prefix).toLowerCase())) continue
    if (allowed) break
    return `denied_get_prefix:${prefix}`
  }
  const segments = new Set((policy?.denied_path_segments || []).map((segment) => String(segment).toLowerCase()))
  for (const segment of canonical.split('/')) {
    const compact = segment.replace(/[^a-z0-9]+/g, '')
    if (segments.has(compact)) return `denied_get_segment:${compact}`
  }
  const safeMethod = SAFE_METHODS.includes(String(method || 'GET').toUpperCase())
  if (!safeMethod && canonical.startsWith('/api/')) {
    const verb = apiVerbSegmentReason(canonical, policy)
    if (verb) return `denied_get_segment:${verb}`
  }
  return null
}

/**
 * Normalise an event to the shape a per-route ignore pattern is written in:
 * scheme + host stripped, ``http_403`` collapsed to ``403``, lower-cased. An
 * event carries the full URL while a pattern is a host-less path, so without
 * this a legitimate viewer 403 never matches its own pattern.
 */
export function normaliseEventText(text) {
  return String(text || '')
    .replace(/https?:\/\/[^\s/]+/gi, '')
    .replace(/\bhttp_(\d{3})\b/gi, '$1')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase()
}

function eventHaystack(event) {
  return normaliseEventText(`${event.signature || ''} ${event.network || ''} ${event.console || ''}`)
}

/**
 * Drop the events covered by a per-route ``ignore`` list. Matching is on the
 * host-less, status-collapsed form. When a ``40x <METHOD> <path>`` pattern
 * matches a response, its paired console (``... status of 403``) and
 * requestfailed entries for the same request are suppressed too: the browser
 * reports one blocked read through several channels.
 */
export function filterIgnoredEvents(events, ignorePatterns) {
  if (!ignorePatterns || ignorePatterns.length === 0) return events
  const patterns = ignorePatterns.map((pattern) => normaliseEventText(pattern))
  const matchedStatuses = new Set()
  const matchedRequests = new Set()
  for (const event of events) {
    const haystack = eventHaystack(event)
    for (const pattern of patterns) {
      if (!haystack.includes(pattern)) continue
      const parsed = pattern.match(/^(\d{3})\s+([a-z]+)\s+(\S+)/)
      if (parsed) {
        matchedStatuses.add(parsed[1])
        matchedRequests.add(`${parsed[2]} ${parsed[3]}`)
      }
    }
  }
  return events.filter((event) => {
    const haystack = eventHaystack(event)
    if (patterns.some((pattern) => haystack.includes(pattern))) return false
    if (matchedStatuses.size > 0) {
      const mentionsStatus = [...matchedStatuses].some((status) => new RegExp(String.raw`\b${status}\b`).test(haystack))
      if (mentionsStatus && /(failed to load|status of|forbidden|unauthorized|bad request|http error)/.test(haystack)) return false
    }
    if (matchedRequests.size > 0) {
      const requestish = String(event.signature || '').startsWith('requestfailed') || event.network?.includes('failed:')
      if (requestish && [...matchedRequests].some((request) => haystack.includes(request))) return false
    }
    return true
  })
}

function attachCapture(page, ctx) {
  const push = (event) => ctx.pending.push(event)
  page.on('console', (message) => {
    if (message.type() === 'error') push({ signature: message.text(), console: message.text() })
  })
  page.on('pageerror', (error) => push({ signature: `pageerror: ${error.message}`, console: error.stack || error.message }))
  page.on('requestfailed', (request) => {
    const errorText = request.failure()?.errorText || ''
    // A navigation cancelled this request before the server answered; it is
    // known noise, not evidence. Everything else is captured.
    if (isCanceledRequestFailure(errorText)) return
    if (isIgnoredUrl(request.url(), ctx.args.config)) return
    const url = redactUrl(request.url())
    push({
      signature: `requestfailed ${request.method()} ${url}`,
      network: `failed: ${request.method()} ${url} ${errorText}`,
    })
  })
  page.on('response', (response) => {
    if (response.status() < 400) return
    if (isIgnoredUrl(response.url(), ctx.args.config)) return
    const url = redactUrl(response.url())
    push({
      signature: `http_${response.status()} ${response.request().method()} ${url}`,
      network: `${response.status()} ${response.request().method()} ${url}`,
    })
  })
}

/** Mask password and api-key/token/secret inputs before a screenshot. */
async function maskSensitive(page) {
  try {
    await page.evaluate(() => {
      for (const input of document.querySelectorAll('input[type="password"]')) {
        input.value = ''
        input.setAttribute('value', '')
      }
      const selector = '[data-testid*="key"], [data-testid*="token"], [data-testid*="secret"]'
      for (const node of document.querySelectorAll(selector)) {
        node.textContent = '[REDACTED]'
      }
    })
  } catch {
    // A screenshot of a page we cannot mutate is still better than none.
  }
}

async function takeScreenshot(page, ctx, label) {
  try {
    mkdirSync(ctx.screenshotDir, { recursive: true })
    await maskSensitive(page)
    const name = `${label}-${ctx.args.runId}.png`.replace(/[^a-zA-Z0-9._-]+/g, '-')
    const target = join(ctx.screenshotDir, name)
    await page.screenshot({ path: target, fullPage: false, timeout: 10_000 })
    return target
  } catch {
    return ''
  }
}

async function collectToasts(page, selectors) {
  const joined = selectors?.length ? selectors.join(',') : DEFAULT_ERROR_SELECTORS.join(',')
  try {
    return await page.$$eval(
      joined,
      (nodes) =>
        nodes
          .filter((node) => node.getClientRects().length > 0)
          .map((node) => (node.innerText || '').trim())
          .filter(Boolean)
          .slice(0, 3),
    )
  } catch {
    return []
  }
}

async function detectBlankOrErrorPage(page, config) {
  const findings = []
  try {
    const text = (await page.locator('body').innerText({ timeout: 2_000 })).trim()
    const minimum = Number(config.crawl?.min_body_text ?? 40)
    if (text.length < minimum) {
      findings.push({ signature: `blank_page body_chars=${text.length}`, network: `page: body_chars=${text.length}` })
    }
  } catch {
    findings.push({ signature: 'blank_page body_unreadable', network: 'page: body_unreadable' })
  }
  // Each probe is independent of the others, so they run together rather than
  // one after another; findings are then appended in selector order, exactly as
  // the sequential walk did. A failed probe means "not present", the normal case.
  const errorPageSelectors = config.crawl?.error_page_selectors || []
  const visibleSelectors = await Promise.all(
    errorPageSelectors.map(async (selector) => {
      try {
        return await page.locator(selector).first().isVisible({ timeout: 500 })
      } catch {
        return false
      }
    }),
  )
  errorPageSelectors.forEach((selector, index) => {
    if (!visibleSelectors[index]) return
    findings.push({ signature: `error_page selector=${selector}`, network: `page: error_page_selector=${selector}` })
  })
  return findings
}

async function discoverControls(page) {
  // The index is the control's position among ALL selector matches. The click
  // stamps the vetted node with a unique attribute, so the index is used only
  // to NAME the node once - never to click by position later.
  return page.$$eval(CONTROL_SELECTOR, (nodes) => {
    const readText = (node, selector) => {
      const found = selector ? node.querySelector(selector) : null
      return found ? String(found.textContent || '') : ''
    }
    return nodes
      .map((node, index) => ({ node, index }))
      .filter(({ node }) => node.getClientRects().length > 0)
      .slice(0, 250)
      .map(({ node, index }) => {
        const tag = node.tagName.toLowerCase()
        const role = (node.getAttribute('role') || (tag === 'a' ? 'a' : tag)).toLowerCase()
        const img = node.querySelector('img')
        return {
          index,
          tag,
          role,
          href: node.getAttribute('href') || '',
          action: 'click',
          aria_label: node.getAttribute('aria-label') || '',
          inner_text: (node.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120),
          title: node.getAttribute('title') || '',
          img_alt: img ? img.getAttribute('alt') || '' : '',
          svg_title: readText(node, 'svg title').replace(/\s+/g, ' ').trim().slice(0, 120),
          value: typeof node.value === 'string' ? node.value.slice(0, 120) : '',
        }
      })
  })
}

function controlKey(control) {
  const label = typeof control.label === 'string' && control.label ? control.label : accessibleName(control)
  return `${control.tag}|${control.role}|${label}|${control.href}`
}

/**
 * Emit everything captured since the last flush and return how many error
 * records were written. The buffer is always drained here - either into
 * records or into a failure - and never discarded.
 */
async function flushStep(page, ctx, { route, action, selector, kind, screenshotLabel, skippedBy }) {
  const toasts = await collectToasts(page, ctx.args.config?.crawl?.error_selectors)
  for (const toast of toasts) {
    ctx.pending.push({ signature: `error_toast: ${toast}`, console: toast })
  }
  if (ctx.currentIgnore.length > 0) {
    ctx.pending = filterIgnoredEvents(ctx.pending, ctx.currentIgnore)
  }
  const pending = ctx.pending.splice(0)
  const allowedWrites = ctx.allowedWrites.splice(0)
  ctx.lastRoute = route
  // Every declared write the guard let through is evidence too: it is recorded
  // as an `ok` record naming the exact method and path, so the artifact shows
  // the single exemption was exercised, on which step, and that nothing else
  // slipped past the guard.
  for (const event of allowedWrites) {
    ctx.emit(
      buildRecord(ctx, {
        kind: 'ok',
        route,
        action,
        selector: event.selector || selector,
        signature: event.signature,
        networkExcerpt: event.network,
      }),
    )
  }
  // An error record must carry an artifact: take a screenshot whenever there
  // is anything to report, not only when login fails.
  const screenshot = pending.length > 0 ? await takeScreenshot(page, ctx, screenshotLabel || slug(route)) : ''
  if (pending.length === 0) {
    ctx.emit(buildRecord(ctx, { kind: kind || 'ok', route, action, selector, signature: '', screenshot }))
    return 0
  }
  for (const event of pending) {
    ctx.emit(
      buildRecord(ctx, {
        kind: 'error',
        route,
        action,
        selector,
        signature: event.signature,
        screenshot,
        consoleExcerpt: event.console || '',
        networkExcerpt: event.network || `page: ${event.signature}`,
      }),
    )
  }
  if (!screenshot) {
    // Emitted above so the events survive in raw.jsonl (the intake marks them
    // rejected, which must fail the run too), but a captured error with no
    // artifact is not evidence: fail rather than look clean.
    const failure = `screenshot_capture_failed route=${route} events=${pending.length} first=${pending[0].signature}`
    ctx.violations.push(failure)
    throw new RunFailed(failure)
  }
  return pending.length
}

/**
 * Flush whatever the previous step left pending before navigating away, so a
 * late event is attributed to the step it belongs to instead of being spliced
 * away. Emits nothing when the buffer is empty.
 */
async function flushPending(page, ctx, { route, action, selector }) {
  if (ctx.pending.length === 0) return 0
  return flushStep(page, ctx, { route, action, selector, kind: 'ok' })
}

/**
 * Ask the policy (never a local substring) whether a path hits a denied marker.
 * The Python predicate decodes percent-encoding and dot-segments, so an encoded
 * ``/%61dmin`` cannot slip past a substring check that only lower-cases.
 */
function deniedMarkerForPath(path) {
  const result = safetyCli(['--check-path'], { path })
  return result.marker || null
}

/**
 * Assert the browser is where the crawl believes it is. A denied marker, a
 * bounce to /login, or a path outside the crawl allowlist fails the run.
 *
 * ``allowedPaths`` is the crawl allowlist (configured union discovered); a
 * member also covers its dynamic descendants. With
 * ``tolerateAllowedRedirect`` - only the entry navigation of a route visit sets
 * it - landing on a DIFFERENT member of that set is reported instead of
 * failing: the app served the signed-in viewer a route it can open, which is
 * access control, not a defect. The denied-marker check still runs first, so
 * the tolerance can never admit a denied path, and a landing outside the set or
 * on /login is still fatal.
 *
 * ``tolerateLockedRedirect`` - again only on the entry navigation - treats the
 * app's dedicated access-denied page (``/locked``) exactly like a landing on
 * another crawl route: a viewer bounced there by the app's own authorisation is
 * reported as a skip, never as ``unexpected_redirect``. It is checked after the
 * denied-marker and /login guards, so it can never swallow either, and it is
 * scoped to ``/locked`` alone: any other unexplained landing still aborts.
 */
async function assertLocation(page, ctx, { expectedPath, allowedPaths, route, action, selector, tolerateAllowedRedirect = false, tolerateLockedRedirect = false }) {
  const actual = new URL(page.url())
  const path = actual.pathname
  // The path checks below say nothing about WHERE they resolved: a redirect to
  // another origin can land on an allowed-looking path while leaving the app
  // (and the guard's same-origin assumption) behind. Compare the origin to the
  // target origin as well, and fail closed when it moved.
  if (!isTargetOrigin(page.url(), ctx.args.baseUrl || ctx.args.config?.target?.base_url)) {
    await abortRun(page, ctx, {
      route,
      action,
      selector,
      signature: `unexpected_origin ${actual.origin} -> ${resolveOrigin(ctx.args.baseUrl || ctx.args.config?.target?.base_url)}`,
      network: `navigation: ${actual.origin}${path} left the target origin`,
    })
  }
  const marker = deniedMarkerForPath(path)
  if (marker) {
    await abortRun(page, ctx, {
      route,
      action,
      selector,
      signature: `denied_route_reached ${path} -> ${marker}`,
      network: `navigation: ${path} hit the denied marker ${marker}`,
    })
  }
  // Exact `/login`, or a `/login/` descendant (the multi-org `login/<slug>`
  // step). Never a substring: `/settings/login-history` is a settings page, not
  // a lost session, and `path.includes('/login')` aborted the crawl on it.
  const loginPath = normalisePath(path).toLowerCase()
  if (loginPath === '/login' || loginPath.startsWith('/login/')) {
    await abortRun(page, ctx, {
      route,
      action,
      selector,
      signature: `unexpected_redirect ${expectedPath || route} -> ${path} (session lost)`,
      network: `navigation: ${path} is the login page`,
    })
  }
  if (tolerateLockedRedirect && normalisePath(path) === '/locked') {
    // The app's access-denied page. The viewer is signed in (the /login guard
    // above passed) and the page is not a denied marker: this is the app
    // refusing a route to the viewer's role, so the caller records a skip.
    return { entered: false, landedOn: normalisePath(path) }
  }
  if (expectedPath !== undefined && expectedPath !== null && expectedPath !== '') {
    // The allowed set is the expected route plus every configured and
    // discovered route, and a route also covers its dynamic descendants
    // (/runs/<id>). The denied-marker check above already ran, so an escape out
    // of a route into a denied area never reaches this comparison.
    const allowed = [...(allowedPaths || []), expectedPath]
    if (!isOnAllowedRoute(path, allowed)) {
      await abortRun(page, ctx, {
        route,
        action,
        selector,
        signature: `unexpected_redirect ${expectedPath} -> ${path}`,
        network: `navigation: ${expectedPath} landed on ${path}, outside the crawl routes`,
      })
    }
    if (tolerateAllowedRedirect && !isOnAllowedRoute(path, [expectedPath])) {
      return { entered: false, landedOn: normalisePath(path) }
    }
  }
  return { entered: true, landedOn: normalisePath(path) }
}

async function abortRun(page, ctx, { route, action, selector, signature, network }) {
  ctx.pending.push({ signature, network: network || `page: ${signature}` })
  ctx.violations.push(signature)
  await flushStep(page, ctx, { route, action, selector, kind: 'error', screenshotLabel: `${slug(route)}-${slug(signature)}` })
  throw new RunFailed(signature)
}

async function login(page, config, args) {
  const loginConfig = config.login || {}
  const base = args.baseUrl || config.target.base_url
  await page.goto(new URL(loginConfig.path || '/login', base).toString(), { waitUntil: 'domcontentloaded' })

  if (loginConfig.org_slug_selector) {
    const slugInput = page.locator(loginConfig.org_slug_selector)
    if (await slugInput.isVisible({ timeout: 2_000 }).catch(() => false)) {
      if (!loginConfig.org_slug) {
        throw new Error('the login page renders an org-slug step; set login.org_slug in the explorer config')
      }
      await slugInput.fill(loginConfig.org_slug)
      await page.locator(loginConfig.org_slug_submit_selector || loginConfig.submit_selector).click()
    }
  }

  await page.locator(loginConfig.email_selector).waitFor({ state: 'visible', timeout: 30_000 })
  await page.locator(loginConfig.email_selector).fill(process.env.EXPLORER_EMAIL || '')
  await page.locator(loginConfig.password_selector).fill(process.env.EXPLORER_PASSWORD || '')
  await page.locator(loginConfig.submit_selector).click()

  if (loginConfig.success_selector) {
    await page.locator(loginConfig.success_selector).waitFor({ state: 'visible', timeout: 60_000 })
  } else {
    await page.waitForURL((url) => !url.pathname.includes('/login'), { timeout: 60_000 })
  }
}

/**
 * Verify the signed-in account is the configured read-only role. Fails closed:
 * a missing/unusable access token, an unreadable body, a non-2xx response or an
 * unexpected role all abort.
 *
 * The access token lives in localStorage, which `page.request` cannot see (it
 * shares only the context's cookies), so it is read from the page and sent as
 * an explicit Bearer credential. Without it the probe is unauthenticated and
 * `/api/v1/auth/me` answers 401 - which says nothing about the role.
 */
async function verifyReadOnly(page, ctx, config) {
  const auth = config.auth || {}
  const endpoint = auth.verify_endpoint || '/api/v1/auth/me'
  const roleField = auth.role_field || 'org_role'
  const required = String(auth.read_only_role || 'viewer').toLowerCase()
  const requireNotSystemAdmin = auth.require_not_system_admin !== false
  const base = ctx.args.baseUrl || config.target.base_url
  let role
  let systemAdmin
  try {
    const token = await page.evaluate(
      (key) => {
        try {
          return window.localStorage.getItem(key)
        } catch {
          return null
        }
      },
      ACCESS_TOKEN_STORAGE_KEY,
    )
    const tokenProblem = accessTokenProblem(token)
    if (tokenProblem) {
      // Never send an unauthenticated probe: a 401 would mask the real reason
      // the read-only guarantee could not be established.
      await abortRun(page, ctx, {
        route: '/login',
        action: 'navigate',
        selector: endpoint,
        signature: `read_only_unverified ${endpoint} no token (${tokenProblem})`,
        network: `auth: ${endpoint} not requested - no access token (${tokenProblem})`,
      })
    }
    const response = await page.request.get(new URL(endpoint, base).toString(), {
      headers: { authorization: `Bearer ${token.trim()}` },
      failOnStatusCode: false,
    })
    if (!response.ok()) {
      await abortRun(page, ctx, {
        route: '/login',
        action: 'navigate',
        selector: endpoint,
        signature: `read_only_unverified ${endpoint} status=${response.status()}`,
        network: `auth: ${endpoint} returned ${response.status()}`,
      })
    }
    const body = await response.json()
    role = String(body?.[roleField] ?? '').toLowerCase()
    systemAdmin = body?.is_system_admin
  } catch (error) {
    if (error instanceof RunFailed) throw error
    await abortRun(page, ctx, {
      route: '/login',
      action: 'navigate',
      selector: endpoint,
      signature: `read_only_unverified ${endpoint} unreadable`,
      network: `auth: ${endpoint} could not be read (${error.message})`,
    })
    return
  }
  if (requireNotSystemAdmin && systemAdmin !== false) {
    // A system admin can write independently of org_role, so a viewer role is
    // not enough: the account must explicitly report is_system_admin === false.
    // Anything else (true, a string, a missing field) fails closed.
    await abortRun(page, ctx, {
      route: '/login',
      action: 'navigate',
      selector: endpoint,
      signature: `read_only_system_admin expected=false actual=${JSON.stringify(systemAdmin ?? null)}`,
      network: `auth: ${endpoint} reported is_system_admin=${JSON.stringify(systemAdmin ?? null)}`,
    })
  }
  if (role !== required) {
    await abortRun(page, ctx, {
      route: '/login',
      action: 'navigate',
      selector: endpoint,
      signature: `read_only_role_mismatch expected=${required} actual=${role || 'none'}`,
      network: `auth: ${endpoint} reported ${roleField}=${role || 'none'}`,
    })
  }
}

/**
 * Abort every write-shaped request. Only GET/HEAD/OPTIONS pass - and even then
 * a mutation-shaped GET (admin API, SSO initiation, a destructive path
 * segment) is aborted - plus the exact auth endpoints the session needs and the
 * exact declared write entries (the one self-preference `PUT /api/v1/me/settings`,
 * matched on both method and path). Every exemption also requires the request to
 * stay on the target origin, so an allowlisted pathname cannot be replayed
 * against another host.
 *
 * Installed BEFORE login so a landing page cannot POST in the window between
 * the first navigation and a post-login install.
 */
async function installRequestGuard(context, ctx) {
  const targetBaseUrl = ctx.args.baseUrl || ctx.args.config?.target?.base_url
  await context.route('**/*', async (route) => {
    const request = route.request()
    const method = request.method().toUpperCase()
    const requestUrl = request.url()
    let pathname = requestUrl
    try {
      pathname = new URL(requestUrl).pathname
    } catch {
      // Keep the raw URL as the path when it cannot be parsed.
    }
    // Every allowance below is an allowance for THIS app. A sub-resource or a
    // beacon that left the target origin never inherits it, whatever its
    // pathname happens to say (`https://elsewhere/api/v1/auth/login` is not the
    // app's login endpoint). An unparseable URL is never the target origin, so
    // this can only fail closed.
    const sameOrigin = isTargetOrigin(requestUrl, targetBaseUrl)
    if (SAFE_METHODS.includes(method)) {
      // The declared GET allowlist is the ONLY exemption from the admin-API
      // prefix deny, and it is exact-path only (see isAllowedGetPath).
      const reason = mutationGetReason(pathname, ctx.policy, resolveAllowedGetPaths(ctx.args.config))
      if (reason) {
        const signature = `blocked_get_request ${method} ${pathname} ${reason}`
        ctx.pending.push({ signature, network: `blocked: ${method} ${pathname} (${reason})` })
        ctx.violations.push(signature)
        await route.abort('blockedbyclient')
        return
      }
      return route.continue()
    }
    // The auth exemption is matched on the SAME canonical, decoded path the
    // server resolves, so an encoded variant of an allowlisted endpoint cannot
    // slip past the exact match (`/api/v1/auth/%6Cogin` decodes to `login`),
    // and on the target origin, so the exemption cannot be replayed elsewhere.
    const canonicalPathname = canonicalPath(pathname)
    if (sameOrigin && method === 'POST' && AUTH_POST_PATHS.includes(canonicalPathname)) return route.continue()
    if (sameOrigin && method === 'POST' && AUTH_POST_PREFIXES.some((prefix) => canonicalPathname.startsWith(prefix))) return route.continue()
    // The declared write exemption: EXACT method + path, on the target origin,
    // and never a path the safety predicate already denies, so a config entry
    // cannot smuggle a write into the admin API or a destructive path
    // (including a plural resource segment such as `PUT /api/v1/runs/x`).
    if (
      sameOrigin &&
      isAllowedWritePath(method, pathname, resolveAllowedWritePaths(ctx.args.config)) &&
      !mutationGetReason(pathname, ctx.policy, [], { method })
    ) {
      ctx.allowedWrites.push({
        selector: pathname,
        signature: `allowed_write_request ${method} ${pathname} (declared self-preference write)`,
        network: `allowed: ${method} ${pathname} (declared self-preference write - the signed-in user's own UI preference)`,
      })
      return route.continue()
    }
    // A request that left the target origin is reported by its full URL: the
    // path alone would read as if the app itself had written.
    const blockedTarget = sameOrigin ? pathname : requestUrl
    const signature = `blocked_write_request ${method} ${blockedTarget}`
    ctx.pending.push({ signature, network: `blocked: ${method} ${blockedTarget} (read-only request guard)` })
    ctx.violations.push(signature)
    await route.abort('blockedbyclient')
  })
}

/**
 * Click the VETTED control, re-located by its key at click time.
 *
 * The plan carries an index, but an async wait between discovery and the click
 * can re-render the page and move an unvetted node into that slot. So the node
 * is found by ``controlKey(match)`` here, stamped, and the stamped key is
 * asserted to equal the vetted key before the click. A node that cannot be
 * re-located is a (safe) miss, never a click on whatever now sits at the index.
 */
async function stampAndClick(page, ctx, match, config) {
  const token = ctx.uniqueToken()
  const expectedKey = controlKey(match)
  const stampedKey = await page.evaluate(
    ({ selector, expectedKey: wanted, tokenValue, nameSources }) => {
      for (const node of document.querySelectorAll('[data-explorer-target]')) delete node.dataset.explorerTarget
      const readText = (node, childSelector) => {
        const found = childSelector ? node.querySelector(childSelector) : null
        return found ? String(found.textContent || '') : ''
      }
      const readName = (node) => {
        const img = node.querySelector('img')
        const values = {
          aria_label: node.getAttribute('aria-label') || '',
          inner_text: (node.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120),
          title: node.getAttribute('title') || '',
          img_alt: img ? img.getAttribute('alt') || '' : '',
          svg_title: readText(node, 'svg title').replace(/\s+/g, ' ').trim().slice(0, 120),
          value: typeof node.value === 'string' ? node.value.slice(0, 120) : '',
        }
        const seen = new Set()
        const parts = []
        for (const field of nameSources) {
          const cleaned = (values[field] || '').replace(/\s+/g, ' ').trim()
          if (cleaned && !seen.has(cleaned)) {
            seen.add(cleaned)
            parts.push(cleaned)
          }
        }
        return parts.join(' ')
      }
      const keyOf = (node) => {
        const tag = node.tagName.toLowerCase()
        const role = (node.getAttribute('role') || (tag === 'a' ? 'a' : tag)).toLowerCase()
        return `${tag}|${role}|${readName(node)}|${node.getAttribute('href') || ''}`
      }
      const nodes = Array.from(document.querySelectorAll(selector)).filter((node) => node.getClientRects().length > 0)
      const node = nodes.find((candidate) => keyOf(candidate) === wanted)
      if (!node) return null
      node.dataset.explorerTarget = tokenValue
      return keyOf(node)
    },
    { selector: CONTROL_SELECTOR, expectedKey, tokenValue: token, nameSources: NAME_SOURCES },
  )
  if (stampedKey === null) return false
  if (stampedKey !== expectedKey) {
    throw new Error(`the stamped control drifted from the vetted one: vetted=${expectedKey} stamped=${stampedKey}`)
  }
  await page.locator(`[data-explorer-target="${token}"]`).click({ timeout: Number(config.crawl?.action_timeout_ms ?? 5_000) })
  return true
}

async function crawlRoute(page, ctx, config, route, allowedPaths) {  // NOSONAR javascript:S3776 - single route crawl; the sequencing is the read-only contract
  const base = ctx.args.baseUrl || config.target.base_url
  const routeUrl = new URL(route.path, base).toString()
  const maxActions = ctx.args.maxActions ?? Number(config.crawl?.max_actions_per_route ?? 8)
  const settle = Number(config.crawl?.settle_ms ?? 750)
  // Residue from the previous step is flushed with the ignore list it was
  // captured under, never spliced away by the next navigation.
  await flushPending(page, ctx, { route: ctx.lastRoute || route.path, action: 'navigate', selector: 'route-start' })
  ctx.currentIgnore = Array.isArray(route.ignore) ? route.ignore : []

  await page.goto(routeUrl, { waitUntil: 'domcontentloaded' })
  await page.waitForTimeout(settle)
  const entry = await assertLocation(page, ctx, {
    expectedPath: route.path,
    allowedPaths,
    tolerateAllowedRedirect: true,
    tolerateLockedRedirect: true,
    route: route.path,
    action: 'navigate',
    selector: route.path,
  })
  if (!entry.entered) {
    // The viewer cannot open this route: the app redirected it to a route the
    // viewer CAN open (no denied marker, not /login, inside the crawl set) or
    // to its access-denied page (/locked). That is access control, not a
    // defect, so it is recorded loudly as a driver skip and the crawl moves on
    // - a route that DOES load is still crawled, and an unexplained redirect
    // still fails (assertLocation).
    await flushStep(page, ctx, {
      route: route.path,
      action: 'navigate',
      selector: `redirect:${entry.landedOn}`,
      kind: 'ok',
    })
    ctx.emit(
      buildRecord(ctx, {
        kind: 'skipped',
        route: route.path,
        action: 'navigate',
        selector: `redirect:${entry.landedOn}`,
        signature: `skipped: viewer_inaccessible_redirect ${route.path} -> ${entry.landedOn}`,
        skippedBy: 'driver',
      }),
    )
    return
  }
  for (const finding of await detectBlankOrErrorPage(page, config)) ctx.pending.push(finding)
  await flushStep(page, ctx, { route: route.path, action: 'navigate', selector: route.path, kind: 'ok' })

  const controls = await discoverControls(page)
  const plan = safetyPlan(route.path, controls)
  const skippedKeys = new Set()
  for (const denied of plan.skipped) {
    const key = `${denied.label}|${denied.reason}`
    if (skippedKeys.has(key)) continue
    skippedKeys.add(key)
    ctx.emit(
      buildRecord(ctx, {
        kind: 'skipped',
        route: route.path,
        action: 'skipped',
        selector: denied.label || denied.href || `index=${denied.index}`,
        signature: `skipped: ${denied.reason}`,
        skippedBy: 'policy',
      }),
    )
  }

  const allowed = plan.click.slice(0, maxActions)
  // Count only the controls the driver was actually offered. The cap is a
  // deliberate limit (a discovered route crawled with max_actions_per_route 0
  // is still discovered, never clicked): counting a truncated-away control
  // would trip the "allowed but clicked none" guard on a run that is behaving
  // exactly as configured.
  ctx.planAllowed += allowed.length
  for (const planned of allowed) {
    if (planned.allowed !== true) {
      throw new Error(`safety plan handed the driver a non-allowed control: ${planned.label}`)
    }
    // Each control starts from a fresh navigation on the one shared page, in
    // vetted order, and every later step below reads the state this one produced.
    await page.goto(routeUrl, { waitUntil: 'domcontentloaded' }) // NOSONAR javascript:S9382 - vetted order, one shared page
    await page.waitForTimeout(settle) // NOSONAR javascript:S9382 - settle must precede the DOM read
    await assertLocation(page, ctx, { expectedPath: route.path, route: route.path, action: 'navigate', selector: route.path }) // NOSONAR javascript:S9382 - observes the navigation just completed
    const fresh = await discoverControls(page) // NOSONAR javascript:S9382 - reads the DOM the previous step loaded
    const match = fresh.find((control) => controlKey(control) === controlKey(planned))
    if (!match) {
      ctx.emit(
        buildRecord(ctx, {
          kind: 'skipped',
          route: route.path,
          action: 'skipped',
          selector: planned.label || planned.href || `index=${planned.index}`,
          signature: 'skipped: control_not_found_on_reload',
          skippedBy: 'driver',
        }),
      )
      continue
    }
    // Re-assert the decision on the fresh node: the DOM changed on reload.
    const recheck = safetyCli(['--decide'], { route: route.path, control: match })
    if (recheck.allowed !== true) {
      ctx.emit(
        buildRecord(ctx, {
          kind: 'skipped',
          route: route.path,
          action: 'skipped',
          selector: planned.label || planned.href || `index=${planned.index}`,
          signature: `skipped: ${recheck.reason}`,
          skippedBy: 'policy',
        }),
      )
      continue
    }
    // The reload's own errors belong to this step; never clear them silently.
    for (const finding of await detectBlankOrErrorPage(page, config)) ctx.pending.push(finding) // NOSONAR javascript:S9382 - one probe before the flush
    await flushStep(page, ctx, { route: route.path, action: 'navigate', selector: route.path, kind: 'ok' }) // NOSONAR javascript:S9382 - buffer drains before the click

    const selector = planned.label || planned.href || `index=${planned.index}`
    try {
      const clicked = await stampAndClick(page, ctx, match, config) // NOSONAR javascript:S9382 - click mutates the shared page
      if (!clicked) throw new Error('the vetted node disappeared before the click')
      ctx.clicksPerformed += 1
      await page.waitForTimeout(settle) // NOSONAR javascript:S9382 - settle must precede the result read
    } catch (error) {
      ctx.pending.push({ signature: `click_failed: ${error.message}`, network: `click: ${error.message}` })
    }
    await assertLocation(page, ctx, { expectedPath: route.path, allowedPaths, route: route.path, action: 'click', selector }) // NOSONAR javascript:S9382 - click navigation checked before the next control
    for (const finding of await detectBlankOrErrorPage(page, config)) ctx.pending.push(finding) // NOSONAR javascript:S9382 - one probe before the flush
    await flushStep(page, ctx, { // NOSONAR javascript:S9382 - per-control evidence flushes in crawl order
      route: route.path,
      action: 'click',
      selector,
      kind: 'ok',
      screenshotLabel: `${slug(route.path)}-${slug(selector)}`,
    })
  }
}

/**
 * Deny every WebSocket on the context, closing each one before any frame is
 * exchanged. A live channel is a side effect the static guard cannot vet.
 *
 * Fail closed: an absent ``routeWebSocket`` is NOT "nothing to deny". A
 * Playwright that cannot enforce the denial refuses to crawl (the caller exits
 * 2) rather than crawling with the guarantee silently missing.
 */
export function denyWebSockets(context) {
  if (!context || typeof context.routeWebSocket !== 'function') {
    throw new Error(
      'Playwright context.routeWebSocket is unavailable; refusing to crawl without WebSocket denial ' +
        '(the read-only guarantee cannot be enforced)',
    )
  }
  return context.routeWebSocket('**', (webSocket) => {
    webSocket.close()
  })
}

/**
 * Deny service workers in every frame.
 *
 * ``newContext({ serviceWorkers: 'block' })`` is the primary guard (the worker
 * never runs and never intercepts traffic), but on current Chromium a page's
 * ``navigator.serviceWorker.register()`` still RESOLVES, so a page could believe
 * it had installed one. The init script rejects the registration outright, so
 * the denial is observable and deterministic.
 *
 * Fail closed: a Playwright that cannot install the init script refuses to
 * crawl rather than crawling with the guarantee missing.
 */
export function blockServiceWorkers(context) {
  if (!context || typeof context.addInitScript !== 'function') {
    throw new Error(
      'Playwright context.addInitScript is unavailable; refusing to crawl without service-worker denial ' +
        '(the read-only guarantee cannot be enforced)',
    )
  }
  return context.addInitScript(() => {
    const deny = () => Promise.reject(new Error('service workers are blocked by the read-only explorer'))
    try {
      const container = navigator.serviceWorker
      if (container) {
        Object.defineProperty(container, 'register', { configurable: true, value: deny })
        Object.defineProperty(container, 'getRegistrations', { configurable: true, value: () => Promise.resolve([]) })
      }
    } catch {
      // Nothing to neutralise on this page; the context-level block still holds.
    }
  })
}

/** Crawl one config and return the process exit code. */
export async function main(argv = process.argv.slice(2)) {  // NOSONAR javascript:S3776 - CLI entry point; the linear startup/teardown order is the contract
  const args = parseArgs(argv)
  const config = loadConfig(resolve(REPO_ROOT, args.config))
  if (args.listRoutes) {
    process.stdout.write(`${config.routes.map((route) => route.path).join('\n')}\n`)
    return 0
  }
  if (!args.out) throw new Error('--out <raw.jsonl> is required')

  const violations = checkRoutes(config.routes)
  if (violations.length > 0) {
    const detail = violations.map((violation) => `${violation.path} (${violation.marker})`).join(', ')
    throw new Error(`configured routes hit the safety deny list: ${detail}`)
  }
  const policy = safetyPolicy()

  const outPath = resolve(args.out)
  const screenshotDir = resolve(args.screenshots || join(dirname(outPath), 'screenshots'))
  mkdirSync(dirname(outPath), { recursive: true })
  writeEmpty(outPath)
  const ctx = makeContext(args, outPath, screenshotDir)
  ctx.args.config = config
  ctx.policy = policy

  if (!process.env.EXPLORER_EMAIL || !process.env.EXPLORER_PASSWORD) {
    throw new Error('EXPLORER_EMAIL and EXPLORER_PASSWORD must be set; the read-only account is required to crawl')
  }

  const { chromium } = loadPlaywright()
  const base = args.baseUrl || config.target.base_url
  const browser = await chromium.launch({ headless: true })
  try {
    const context = await browser.newContext({ baseURL: base, viewport: { width: 1280, height: 900 }, serviceWorkers: 'block' })
    // WebSockets are denied, and the denial is mandatory: an older Playwright
    // without routeWebSocket would otherwise crawl with the guarantee missing.
    await denyWebSockets(context)
    // Service workers: context-level block plus an explicit rejection of
    // navigator.serviceWorker.register(), both fail-closed.
    await blockServiceWorkers(context)
    const page = await context.newPage()
    attachCapture(page, ctx)
    // Install the guard BEFORE login: otherwise the landing/login page can POST
    // in the window before the post-login install.
    await installRequestGuard(context, ctx)
    const loginRoute = config.login?.path || '/login'
    const loginIgnore = Array.isArray(config.login?.ignore) ? config.login.ignore : []
    try {
      await login(page, config, args)
    } catch (error) {
      if (error instanceof RunFailed) return 2
      ctx.emit(
        buildRecord(ctx, {
          kind: 'error',
          route: loginRoute,
          action: 'navigate',
          selector: config.login?.submit_selector || 'login-submit',
          signature: `login_failed: ${error.message.split('\n')[0]}`,
          screenshot: await takeScreenshot(page, ctx, 'login-failed'),
          network: `login: ${error.message.split('\n')[0]}`,
        }),
      )
      // The run is failing either way, but what the page captured before the
      // failure is still evidence: flush it rather than leave it in the buffer.
      ctx.currentIgnore = loginIgnore
      try {
        await flushPending(page, ctx, { route: loginRoute, action: 'navigate', selector: 'login' })
      } catch (flushError) {
        if (!(flushError instanceof RunFailed)) throw flushError
      }
      return 2
    }
    // The login step is evidence like any other: whatever it captured (a
    // pageerror, a console error, a 5xx or a blocked write) is flushed for the
    // login route. Only a configured login.ignore pattern drops it, and a
    // captured error fails the run: an entry point that throws is not a clean
    // session, and discarding the buffer would report exit 0 over it.
    ctx.currentIgnore = loginIgnore
    const loginErrors = await flushStep(page, ctx, { route: loginRoute, action: 'navigate', selector: 'login', kind: 'ok' })
    if (loginErrors > 0) {
      process.stderr.write(
        `the login step captured ${loginErrors} error(s); refusing to report the run as clean\n`,
      )
      return 2
    }
    await verifyReadOnly(page, ctx, config)
    try {
      // The crawl is what the viewer can see: the configured routes are the
      // seed, and the signed-in shell's same-origin navigation is discovered
      // and crawled too (a viewer-inaccessible route is never a failure).
      const loginPath = config.login?.path || '/login'
      const discoveredRoutes = await discoverNavigation(page, {
        baseUrl: base,
        excludePaths: [loginPath, '/login'],
        settleMs: Number(config.crawl?.settle_ms ?? 750),
      })
      const crawlRoutes = mergeCrawlRoutes(config.routes, discoveredRoutes)
      const allowedPaths = allowedRoutePaths(crawlRoutes)
      // An empty discovery is a state the run must STATE, not hide: the crawl
      // then covers the configured seed only, and a reader needs to know that
      // without inferring it from a missing list.
      const discoveryEmpty = discoveredRoutes.length === 0
      const discoveryLine = discoveryEmpty
        ? 'discovered routes (0): (none) - discovery found no same-origin navigation links; crawling the configured seed only\n'
        : `discovered routes (${discoveredRoutes.length}): ${discoveredRoutes.join(' ')}\n`
      process.stdout.write(discoveryLine)
      ctx.emit(
        buildRecord(ctx, {
          kind: 'ok',
          route: normalisePath(new URL(page.url()).pathname),
          action: 'navigate',
          selector: discoveryEmpty ? 'navigation-discovery-empty' : 'navigation-discovery',
          networkExcerpt: discoveryEmpty
            ? 'discovered_routes: (none) - discovery found no same-origin navigation links; crawling the configured seed only'
            : `discovered_routes: ${discoveredRoutes.join(' ')}`,
          discoveredRoutes,
        }),
      )
      for (const route of crawlRoutes) {
        // Route crawls share browser/context buffers and emitted evidence;
        // preserving route order is part of the read-only contract.
        await crawlRoute(page, ctx, config, route, allowedPaths) // NOSONAR javascript:S9382 - shared crawl state is intentionally sequential
      }
      // Probe an authenticated endpoint AFTER the crawl: a session that died
      // mid-run would otherwise leave every route recorded as ok.
      await verifyReadOnly(page, ctx, config)
    } catch (error) {
      if (!(error instanceof RunFailed)) throw error
      if (ctx.violations.length > 0) {
        process.stderr.write(`read-only violations: ${ctx.violations.join('; ')}\n`)
      }
      return 2
    }
    if (ctx.pending.length > 0) {
      // Anything captured after the last route (a late blocked request) still
      // becomes an error record with its screenshot.
      ctx.currentIgnore = []
      try {
        await flushStep(page, ctx, { route: config.routes[0].path, action: 'navigate', selector: 'crawl-end', kind: 'ok' })
      } catch (error) {
        if (!(error instanceof RunFailed)) throw error
        process.stderr.write(`read-only violations: ${ctx.violations.join('; ')}\n`)
        return 2
      }
    }
    if (ctx.violations.length > 0) {
      process.stderr.write(`read-only violations: ${ctx.violations.join('; ')}\n`)
      return 2
    }
    if (ctx.planAllowed > 0 && ctx.clicksPerformed === 0) {
      process.stderr.write(
        `the safety plan allowed ${ctx.planAllowed} control(s) but the driver clicked none; refusing to report a clean crawl\n`,
      )
      return 2
    }
    await context.close()
    return 0
  } finally {
    await browser.close()
  }
}

function writeEmpty(path) {
  writeFileSync(path, '')
}

const invokedDirectly = process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)
if (invokedDirectly) {
  try {
    process.exit(await main())
  } catch (error) {
    process.stderr.write(`nightly-explorer driver failed: ${error.stack || error.message}\n`)
    process.exit(2)
  }
}
