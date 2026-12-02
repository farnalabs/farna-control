#!/usr/bin/env node
/**
 * FAR-2707 - runtime proof for the read-only driver.
 *
 * Runs scripts/explorer/drive.mjs (real Chromium) against a local stub app and
 * asserts the safety behaviours that unit tests cannot observe in a browser:
 *
 *   A. an unlabelled control, a "Sign out" link and a control whose
 *      aria-label hides "Delete" are all SKIPPED (never clicked), while a
 *      plain in-app link IS clicked;
 *   B. a POST issued by the page is aborted and fails the run;
 *   C. a configured route that redirects to /login fails the run;
 *   D. a configured route that lands on a denied marker fails the run;
 *   E. a configured admin route fails at STARTUP, before the browser opens.
 *   K. a page's `new WebSocket()` is closed before any frame (and a context
 *      without `routeWebSocket` refuses to crawl at all);
 *   L. `navigator.serviceWorker.register()` is refused by the blocked-worker
 *      context;
 *   M. a page-issued `GET /api/v1/admin/users` is aborted as
 *      `blocked_get_request` and fails the run;
 *   N. a configured route's dynamic descendant (/runs/123) is allowed and
 *      crawled, while a click that redirects into /admin is still denied;
 *   S. a page-issued `GET /api/v1/admin/tiers` - the public tiers/pricing read
 *      the login page performs before authentication - is allowed when the
 *      config lists it under `guard.allowed_get_paths`, and the exemption is
 *      EXACT: a longer path under it, `/api/v1/admin/users`, and a destructive
 *      path segment stay denied;
 *   W. the ONE declared non-GET write - `PUT /api/v1/me/settings`, the signed-in
 *      user's own UI preference - passes and is recorded as an allowed
 *      self-preference write, while `POST /api/v1/me/settings` and
 *      `PUT /api/v1/runs/x` stay aborted and a malformed allowlist entry fails
 *      the run at load;
 *   O. a login page that throws yields an error record and a non-zero exit;
 *   P. a captured error whose screenshot cannot be written fails the run
 *      instead of being emitted as a schema-invalid all-clear;
 *   Q. the driver process exits 2 when Playwright cannot deny WebSockets;
 *   R. a login-page error is flushed and fails the run, and the matching
 *      `login.ignore` pattern is the only thing that drops it.
 *
 * Usage: node scripts/explorer/proof/drive-proof.mjs
 * Exit code 0 = every proof held; 1 = a proof failed.
 */

import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const REPO_ROOT = resolve(HERE, '..', '..', '..')
const DRIVER = join(REPO_ROOT, 'scripts', 'explorer', 'drive.mjs')

const failures = []
function check(label, condition, detail = '') {
  if (condition) {
    process.stdout.write(`PASS ${label}\n`)
  } else {
    process.stdout.write(`FAIL ${label}${detail ? ` :: ${detail}` : ''}\n`)
    failures.push(label)
  }
}

//: The access token the stub login mints. JWT-shaped so it is a realistic
//: Bearer credential: the driver refuses an empty or malformed token.
const STUB_TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzdHViIn0.c3R1Yi1zaWduYXR1cmU'

//: A login form that mints a session exactly as the frontend does. `storeToken`
//: controls whether the access token reaches localStorage: with it false the
//: page is authenticated in the browser's own view but the driver's probe has
//: no credential, which must fail closed.
function loginForm({ next, storeToken = true }) {
  if (storeToken) {
    return `
    <form id="f"><input data-testid="login-email"><input data-testid="login-password" type="password">
    <button data-testid="login-submit">Sign in</button></form>
    <script>
      document.getElementById('f').addEventListener('submit', async (event) => {
        event.preventDefault()
        const response = await fetch('/api/v1/auth/login', {method: 'POST', headers: {'content-type': 'application/json'}, body: '{}'})
        const body = await response.json()
        localStorage.setItem('modulo_access_token', body.access_token)
        window.location.href = '${next}'
      })
      document.querySelector('[data-testid="login-submit"]').addEventListener('click', (event) => {
        event.preventDefault()
        document.getElementById('f').dispatchEvent(new Event('submit'))
      })
    </script>`
  }
  return `
    <form id="f"><input data-testid="login-email"><input data-testid="login-password" type="password">
    <button data-testid="login-submit">Sign in</button></form>
    <script>
      document.getElementById('f').addEventListener('submit', async (event) => {
        event.preventDefault()
        await fetch('/api/v1/auth/login', {method: 'POST', headers: {'content-type': 'application/json'}, body: '{}'})
        window.location.href = '${next}'
      })
      document.querySelector('[data-testid="login-submit"]').addEventListener('click', (event) => {
        event.preventDefault()
        document.getElementById('f').dispatchEvent(new Event('submit'))
      })
    </script>`
}

const pages = {
  '/login': `<!doctype html><html><body>${loginForm({ next: '/dashboard' })}</body></html>`,
  // The same login, minus the token: the browser thinks it is signed in (it
  // navigates to the dashboard) but localStorage holds no credential, so the
  // read-only probe must fail closed instead of sending an unauthenticated GET.
  '/login-notoken': `<!doctype html><html><body>${loginForm({ next: '/dashboard', storeToken: false })}</body></html>`,
  // A login page with one expected-but-noisy read (a 401) that completes
  // BEFORE the submit, so the timing is deterministic. With no login.ignore it
  // fails the run; with the matching pattern it does not.
  '/login-noise': `<!doctype html><html><body>
    <form id="f"><input data-testid="login-email"><input data-testid="login-password" type="password">
    <button data-testid="login-submit">Sign in</button></form>
    <script>
      const noise = fetch('/api/v1/login-noise').catch(() => {})
      document.getElementById('f').addEventListener('submit', async (event) => {
        event.preventDefault()
        await noise
        const response = await fetch('/api/v1/auth/login', {method: 'POST', headers: {'content-type': 'application/json'}, body: '{}'})
        const body = await response.json()
        localStorage.setItem('modulo_access_token', body.access_token)
        window.location.href = '/dashboard'
      })
      document.querySelector('[data-testid="login-submit"]').addEventListener('click', (event) => {
        event.preventDefault()
        document.getElementById('f').dispatchEvent(new Event('submit'))
      })
    </script></body></html>`,
  // A login page that also POSTs a write the moment it loads: with the guard
  // installed AFTER login this POST would reach the server before the guard is
  // live. The run must fail.
  '/login-pre': `<!doctype html><html><body>${loginForm({ next: '/' })}
    <script>fetch('/api/v1/proof-write', {method: 'POST', body: '{}'}).catch(() => {})</script>
    </body></html>`,
  // A login page that throws while it loads. The error must be flushed for the
  // login route (not spliced away) and must fail the run.
  '/login-throw': `<!doctype html><html><body>${loginForm({ next: '/dashboard' })}
    <script>throw new Error('proof login page explosion')</script>
    </body></html>`,
  '/dashboard': `<!doctype html><html><body>
    <main><h1>Dashboard page with enough body text to pass the blank-page check.</h1>
    <a href="/runs">Runs</a>
    <a href="/"><span>Open evidence</span></a>
    <a href="/logout">Sign out</a>
    <a href="/runs"><span></span></a>
    <button aria-label="Options">Delete report</button>
    <button>Untitled action</button>
    </main></body></html>`,
  '/': '<!doctype html><html><body><h1>Home page with enough body text to pass the blank-page check.</h1></body></html>',
  // A signed-in shell whose navigation is the only description of what this
  // viewer can reach: /extra is a real route, /admin is denied, the
  // protocol-relative link is another origin and /logout is a session side
  // effect. Only /extra may become a crawl route.
  '/login-nav': `<!doctype html><html><body>${loginForm({ next: '/nav-shell' })}</body></html>`,
  '/nav-shell': `<!doctype html><html><body>
    <h1>Navigation shell page with enough body text to pass the blank-page check.</h1>
    <nav>
      <a href="/extra">Extra</a>
      <a href="/admin">Admin area</a>
      <a href="//example.test/outside">External docs</a>
      <a href="/logout">Sign out</a>
    </nav>
    </body></html>`,
  '/extra': '<!doctype html><html><body><h1>Extra page with enough body text to pass the blank-page check.</h1></body></html>',
  // A shell whose only navigation link sits OUTSIDE <nav>/<aside>/role="navigation":
  // a plain a[href^="/"] anywhere in the rendered shell must be discovered.
  '/login-plain': `<!doctype html><html><body>${loginForm({ next: '/plain-shell' })}</body></html>`,
  '/plain-shell': `<!doctype html><html><body>
    <h1>Plain link shell page with enough body text to pass the blank-page check.</h1>
    <div class="sidebar"><a href="/plain-until">Reachable destination</a></div>
    </body></html>`,
  '/plain-until': '<!doctype html><html><body><h1>Plain destination page with enough body text to pass the blank-page check.</h1></body></html>',
  // The app's access-denied page a viewer is bounced to for a route it may not
  // open. It is not a denied safety marker and not /login: a route-entry
  // landing here is a driver skip, not a failure.
  '/locked': '<!doctype html><html><body><h1>Access denied page with enough body text to pass the blank-page check.</h1></body></html>',
  '/runs': `<!doctype html><html><body>
    <h1>Runs list page with enough body text to pass the blank-page check.</h1>
    <a href="/runs/123"><span>Open details</span></a>
    <a href="/admin"><span>Open admin</span></a>
    </body></html>`,
  '/runs/123': '<!doctype html><html><body><h1>Run detail page with enough body text to pass the blank-page check.</h1></body></html>',
  // A page whose only clickable link looks safe but redirects into /admin: the
  // descendant rule must not open a path around the denied-marker check.
  '/runs-escape': `<!doctype html><html><body>
    <h1>Runs escape page with enough body text to pass the blank-page check.</h1>
    <a href="/runs/legacy"><span>Open details</span></a>
    </body></html>`,
  // A WebSocket the page opens on load. It must be closed before any frame.
  '/proof-ws': `<!doctype html><html><body>
    <h1>WebSocket proof page with enough body text to pass the blank-page check.</h1>
    <script>
      try {
        const socket = new WebSocket('ws://' + location.host + '/proof-ws-endpoint')
        socket.onopen = () => { fetch('/proof-ws-open').catch(() => {}) }
        socket.onclose = () => { fetch('/proof-ws-closed').catch(() => {}) }
        socket.onerror = () => { fetch('/proof-ws-closed').catch(() => {}) }
      } catch {
        fetch('/proof-ws-blocked').catch(() => {})
      }
    </script></body></html>`,
  // A page that registers a service worker. The blocked-worker context must
  // refuse it.
  '/proof-sw': `<!doctype html><html><body>
    <h1>Service worker proof page with enough body text to pass the blank-page check.</h1>
    <script>
      const blocked = () => { fetch('/proof-sw-blocked').catch(() => {}) }
      if (!navigator.serviceWorker) {
        blocked()
      } else {
        navigator.serviceWorker.register('/proof-sw.js').then(
          () => { fetch('/proof-sw-registered').catch(() => {}) },
          blocked,
        )
      }
    </script></body></html>`,
  // A page that issues a mutation-shaped GET: the admin API.
  '/proof-get': `<!doctype html><html><body>
    <h1>Mutation GET proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/admin/users').catch(() => {})</script></body></html>`,
  // A page that issues the ONE mutation-shaped GET the login flow legitimately
  // needs: the public tiers/pricing read. Allowed only when the config declares
  // it under guard.allowed_get_paths.
  '/proof-get-allowed': `<!doctype html><html><body>
    <h1>Allowlisted GET proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/admin/tiers').catch(() => {})</script></body></html>`,
  '/proof-post': `<!doctype html><html><body>
    <h1>Post proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/runs', {method: 'POST', body: '{}'})</script></body></html>`,
  // A page that saves the signed-in user's own UI preference with the ONE
  // declared write: `PUT /api/v1/me/settings` must pass the guard (otherwise
  // no page can be crawled) and be recorded as an allowed self-preference
  // write.
  '/proof-self-preference': `<!doctype html><html><body>
    <h1>Self-preference write proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/me/settings', {method: 'PUT', headers: {'content-type': 'application/json'}, body: '{}'}).catch(() => {})</script></body></html>`,
  // The SAME path with a different method: the exemption is method-exact.
  '/proof-post-self-preference': `<!doctype html><html><body>
    <h1>Method-exact proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/me/settings', {method: 'POST', body: '{}'}).catch(() => {})</script></body></html>`,
  // The SAME method on a different path: the exemption is path-exact.
  '/proof-put-other': `<!doctype html><html><body>
    <h1>Path-exact proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/runs/x', {method: 'PUT', body: '{}'}).catch(() => {})</script></body></html>`,
  '/proof-denied': '',
  '/settings/notifications': `<!doctype html><html><body>
    <h1>Notifications settings page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/notifications/in-app/preferences').catch(() => {})</script></body></html>`,
  // A page that keeps prepending denied decoy links, so the index a plan was
  // built with no longer points at the vetted control by click time.
  '/proof-rerender': `<!doctype html><html><body>
    <h1>Re-render proof page with enough body text to pass the blank-page check.</h1>
    <div id="list"><a href="/">Open evidence</a></div>
    <script>
      let added = 0
      const timer = setInterval(() => {
        if (added >= 60) { clearInterval(timer); return }
        const decoy = document.createElement('a')
        decoy.href = '/admin/users'
        decoy.textContent = 'Archive run ' + added
        document.getElementById('list').prepend(decoy)
        added += 1
      }, 10)
    </script></body></html>`,
}


//: Every path the browser asked the stub for. Lets a proof assert on a request
//: the DRIVER has no record of (a page fetch fired by a WebSocket close).
const requestLog = []

//: The Authorization header of every read-only probe (`/api/v1/auth/me*`).
//: Sliced per run so a proof can assert the driver sent the stored token.
const authLog = []

function handleAuthRoute(url, request, response, authorization) {
  if (url.pathname === '/api/v1/auth/login' && request.method === 'POST') {
    response.writeHead(200, { 'content-type': 'application/json', 'set-cookie': 'modulo_session=stub; Path=/' })
    response.end(JSON.stringify({ access_token: STUB_TOKEN }))
    return true
  }
  if (url.pathname === '/api/v1/auth/me') {
    // The token lives in localStorage, so the probe MUST send it explicitly.
    // Without the Bearer header this is an unauthenticated request.
    if (authorization !== `Bearer ${STUB_TOKEN}`) {
      response.writeHead(401, { 'content-type': 'application/json' })
      response.end('{"detail":"unauthenticated"}')
      return true
    }
    response.writeHead(200, { 'content-type': 'application/json' })
    response.end('{"id":"stub","email":"stub@example.test","org_role":"viewer","is_system_admin":false}')
    return true
  }
  if (url.pathname === '/api/v1/auth/me-admin') {
    // A viewer role, but a system admin: authorises writes independently.
    if (authorization !== `Bearer ${STUB_TOKEN}`) {
      response.writeHead(401, { 'content-type': 'application/json' })
      response.end('{"detail":"unauthenticated"}')
      return true
    }
    response.writeHead(200, { 'content-type': 'application/json' })
    response.end('{"id":"stub","email":"stub@example.test","org_role":"viewer","is_system_admin":true}')
    return true
  }
  if (url.pathname === '/api/v1/login-noise') {
    response.writeHead(401, { 'content-type': 'application/json' })
    response.end('{"detail":"unauthenticated"}')
    return true
  }
  return false
}

function handleApiRoute(url, request, response) {
  if (url.pathname === '/api/v1/notifications/in-app/preferences') {
    response.writeHead(403, { 'content-type': 'application/json' })
    response.end('{"detail":"forbidden for viewers"}')
    return true
  }
  if (url.pathname === '/api/v1/proof-write' && request.method === 'POST') {
    response.writeHead(201, { 'content-type': 'application/json' })
    response.end('{"written":true}')
    return true
  }
  // The one declared write (the signed-in user's own UI preference) and the
  // near-misses. A 200 means the request REACHED the stub, which the guard
  // only lets happen for the exact allowed pair; a blocked request never gets
  // here, so the W proofs fail only through the guard.
  if (url.pathname === '/api/v1/me/settings') {
    response.writeHead(200, { 'content-type': 'application/json' })
    response.end('{"ok":true}')
    return true
  }
  if (url.pathname === '/api/v1/runs/x') {
    response.writeHead(200, { 'content-type': 'application/json' })
    response.end('{"ok":true}')
    return true
  }
  if (url.pathname === '/api/v1/admin/tiers') {
    // The allowlisted public tiers read. It must reach the stub, which means
    // the driver let it through the guard.
    response.writeHead(200, { 'content-type': 'application/json' })
    response.end('{"tiers":[]}')
    return true
  }
  // Page-report channels for the WebSocket / service-worker proofs. A 204 is
  // not an error, so the driver records nothing: the assertion reads the
  // request log instead.
  if (['/proof-ws-open', '/proof-ws-closed', '/proof-ws-blocked', '/proof-sw-blocked', '/proof-sw-registered'].includes(url.pathname)) {
    response.writeHead(204)
    response.end()
    return true
  }
  if (url.pathname === '/proof-sw.js') {
    response.writeHead(200, { 'content-type': 'text/javascript' })
    response.end("self.addEventListener('install', () => {})")
    return true
  }
  return false
}

function handleRedirectRoute(url, response) {
  if (url.pathname === '/proof-redirect') {
    response.writeHead(302, { location: '/login' })
    response.end()
    return true
  }
  if (url.pathname === '/runs/legacy') {
    // A link the policy allows whose target redirects into the denied area.
    response.writeHead(302, { location: '/admin' })
    response.end()
    return true
  }
  if (url.pathname === '/proof-denied') {
    response.writeHead(302, { location: '/admin/users' })
    response.end()
    return true
  }
  if (url.pathname === '/proof-viewer-blocked') {
    // The app's own access control: a route this viewer may not open is
    // redirected to a route the viewer CAN open. Legitimate, not a defect.
    response.writeHead(302, { location: '/' })
    response.end()
    return true
  }
  if (url.pathname === '/proof-locked') {
    // The same access control, expressed as the app's dedicated /locked page
    // rather than a route the viewer can open.
    response.writeHead(302, { location: '/locked' })
    response.end()
    return true
  }
  if (url.pathname === '/admin/users') {
    response.writeHead(200, { 'content-type': 'text/html' })
    response.end('<html><body><h1>Admin users page with enough body text to pass the blank-page check.</h1></body></html>')
    return true
  }
  return false
}

function servePage(url, response) {
  const body = pages[url.pathname]
  if (body === undefined) {
    response.writeHead(404, { 'content-type': 'text/html' })
    response.end('<html><body>not found</body></html>')
    return
  }
  response.writeHead(200, { 'content-type': 'text/html' })
  response.end(body)
}

function startServer() {
  const server = createServer((request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1')
    requestLog.push(url.pathname)
    const authorization = String(request.headers.authorization || '')
    if (url.pathname.startsWith('/api/v1/auth/me')) authLog.push({ pathname: url.pathname, authorization })

    if (handleAuthRoute(url, request, response, authorization)) return
    if (handleApiRoute(url, request, response)) return
    if (handleRedirectRoute(url, response)) return
    servePage(url, response)
  })
  return new Promise((resolveServer) => {
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address()
      resolveServer({ server, baseUrl: `http://127.0.0.1:${port}` })
    })
  })
}

function writeConfig(root, name, routes, overrides = {}) {
  const config = {
    target: { base_url: 'http://127.0.0.1:1', environment: 'stub' },
    login: {
      path: '/login',
      email_selector: '[data-testid="login-email"]',
      password_selector: '[data-testid="login-password"]',
      submit_selector: '[data-testid="login-submit"]',
      ...(overrides.login || {}),
    },
    auth: {
      verify_endpoint: '/api/v1/auth/me',
      role_field: 'org_role',
      read_only_role: 'viewer',
      require_not_system_admin: true,
      ...(overrides.auth || {}),
    },
    ...(overrides.guard === undefined ? {} : { guard: overrides.guard }),
    routes,
    crawl: { max_actions_per_route: 4, settle_ms: 50, action_timeout_ms: 2000, min_body_text: 10, ...(overrides.crawl || {}) },
  }
  const path = join(root, `${name}.json`)
  writeFileSync(path, JSON.stringify(config, null, 2))
  return path
}

/**
 * Run the driver ASYNCHRONOUSLY. A synchronous spawn would block the parent's
 * event loop and the stub server could never answer the child's requests.
 */
function runDriver(root, name, configPath, baseUrl, options = {}) {
  const out = join(root, `${name}.jsonl`)
  const screenshots = options.screenshots || join(root, `${name}-shots`)
  const logStart = requestLog.length
  const authStart = authLog.length
  return new Promise((resolveRun) => {
    const child = spawn(
      process.execPath,
      [
        ...(options.nodeArgs || []),
        DRIVER,
        '--config',
        configPath,
        '--out',
        out,
        '--screenshots',
        screenshots,
        '--base-url',
        baseUrl,
        '--run-id',
        name,
      ],
      {
        env: { ...process.env, ...(options.env || {}), EXPLORER_EMAIL: 'stub@example.test', EXPLORER_PASSWORD: 'stub' },
      },
    )
    let stderr = ''
    let stdout = ''
    child.stdout.on('data', (chunk) => {
      stdout += chunk
    })
    child.stderr.on('data', (chunk) => {
      stderr += chunk
    })
    const timer = setTimeout(() => {
      stderr += '\n[proof] driver timed out\n'
      child.kill('SIGKILL')
    }, 90_000)
    child.on('exit', (status) => {
      clearTimeout(timer)
      let records = []
      try {
        records = readFileSync(out, 'utf8')
          .split('\n')
          .filter((line) => line.trim())
          .map((line) => JSON.parse(line))
      } catch {
        records = []
      }
      resolveRun({ status, stderr, stdout, records, requests: requestLog.slice(logStart), auths: authLog.slice(authStart) })
    })
  })
}

function signatures(records) {
  return records.map((record) => record.error_signature || '')
}

async function main() {
  const root = mkdtempSync(join(tmpdir(), 'explorer-proof-'))
  mkdirSync(root, { recursive: true })
  return startServer().then(async ({ server, baseUrl }) => {
    try {
      // A. skip proof + a real click.
      const happy = writeConfig(root, 'happy', [
        { name: 'dashboard', path: '/dashboard', minimum_role: 'viewer' },
        { name: 'home', path: '/', minimum_role: 'viewer' },
      ])
      const runA = await runDriver(root, 'happy', happy, baseUrl)
      const skipped = runA.records.filter((record) => record.kind === 'skipped')
      const reasons = skipped.map((record) => record.error_signature)
      check('A. run completes', runA.status === 0, `status=${runA.status} ${runA.stderr}`)
      check('A. an unlabelled control is skipped', reasons.includes('skipped: unlabelled_control'), JSON.stringify(reasons))
      check('A. "Sign out" is skipped', reasons.includes('skipped: denied_phrase:sign out'), JSON.stringify(reasons))
      check('A. aria-label cannot hide "Delete"', reasons.includes('skipped: destructive_verb:delete'), JSON.stringify(reasons))
      check(
        'A. a plain in-app link IS clicked',
        runA.records.some((record) => record.kind !== 'skipped' && record.action === 'click'),
        JSON.stringify(runA.records.map((record) => `${record.action}:${record.error_signature}`)),
      )
      check(
        'A. policy skips are labelled skipped_by=policy',
        skipped.every((record) => record.skipped_by === 'policy'),
        JSON.stringify(skipped.map((record) => record.skipped_by)),
      )

      // B. a page-issued POST is aborted and fails the run.
      const post = writeConfig(root, 'post', [{ name: 'post', path: '/proof-post', minimum_role: 'viewer' }])
      const runB = await runDriver(root, 'post', post, baseUrl)
      const blocked = runB.records.filter((record) => String(record.error_signature).includes('blocked_write_request POST /api/v1/runs'))
      check('B. run fails on a blocked POST', runB.status === 2, `status=${runB.status}`)
      check('B. the aborted request is an error record', blocked.length > 0, JSON.stringify(signatures(runB.records)))
      check(
        'B. the blocked record carries a screenshot and a network observation',
        blocked.every((record) => Boolean(record.screenshot) && Boolean(record.network)),
        JSON.stringify(blocked.map((record) => ({ screenshot: record.screenshot, network: record.network }))),
      )

      // C. a redirect to /login fails the run.
      const redirect = writeConfig(root, 'redirect', [{ name: 'redirect', path: '/proof-redirect', minimum_role: 'viewer' }])
      const runC = await runDriver(root, 'redirect', redirect, baseUrl)
      check('C. run fails on a login redirect', runC.status === 2, `status=${runC.status}`)
      check(
        'C. the redirect is recorded',
        signatures(runC.records).some((signature) => signature.startsWith('unexpected_redirect /proof-redirect -> /login')),
        JSON.stringify(signatures(runC.records)),
      )

      // D. landing on a denied marker fails the run.
      const denied = writeConfig(root, 'denied', [{ name: 'denied', path: '/proof-denied', minimum_role: 'viewer' }])
      const runD = await runDriver(root, 'denied', denied, baseUrl)
      check('D. run fails on a denied route', runD.status === 2, `status=${runD.status}`)
      check(
        'D. the denied marker is recorded',
        signatures(runD.records).some((signature) => signature.startsWith('denied_route_reached /admin/users')),
        JSON.stringify(signatures(runD.records)),
      )

      // E. an admin route fails at startup, before login.
      const admin = writeConfig(root, 'admin', [{ name: 'admin', path: '/admin/users', minimum_role: 'viewer' }])
      const runE = await runDriver(root, 'admin', admin, baseUrl)
      check('E. run fails at startup on an admin route', runE.status === 2, `status=${runE.status}`)
      check('E. no evidence was written', runE.records.length === 0, JSON.stringify(signatures(runE.records)))
      check('E. the failure names the deny list', runE.stderr.includes('safety deny list'), runE.stderr.trim())

      // F. a landing/login page POST is blocked because the guard is live
      // BEFORE login. With the old post-login install this write escaped.
      const pre = writeConfig(root, 'pre', [{ name: 'home', path: '/', minimum_role: 'viewer' }], { login: { path: '/login-pre' } })
      const runF = await runDriver(root, 'pre', pre, baseUrl)
      check('F. a pre-login page POST fails the run', runF.status === 2, `status=${runF.status}`)
      check(
        'F. the pre-login POST is a blocked_write_request record',
        signatures(runF.records).some((signature) => signature.includes('blocked_write_request POST /api/v1/proof-write')),
        JSON.stringify(signatures(runF.records)),
      )

      // G. a percent-encoded denied route fails at startup, before login.
      const encoded = writeConfig(root, 'encoded', [{ name: 'encoded', path: '/%61dmin', minimum_role: 'viewer' }])
      const runG = await runDriver(root, 'encoded', encoded, baseUrl)
      check('G. an encoded admin route fails at startup', runG.status === 2, `status=${runG.status}`)
      check('G. no evidence was written', runG.records.length === 0, JSON.stringify(signatures(runG.records)))
      check('G. the failure names the deny list', runG.stderr.includes('safety deny list'), runG.stderr.trim())

      // H. a viewer role with is_system_admin=true is not read-only.
      const sysadmin = writeConfig(root, 'sysadmin', [{ name: 'dashboard', path: '/dashboard', minimum_role: 'viewer' }], {
        auth: { verify_endpoint: '/api/v1/auth/me-admin' },
      })
      const runH = await runDriver(root, 'sysadmin', sysadmin, baseUrl)
      check('H. viewer + system admin fails the run', runH.status === 2, `status=${runH.status}`)
      check(
        'H. the system-admin mismatch is recorded',
        signatures(runH.records).some((signature) => signature.startsWith('read_only_system_admin expected=false actual=true')),
        JSON.stringify(signatures(runH.records)),
      )

      // U. The read-only probe reads the access token from localStorage and
      // sends it as a Bearer credential. The stub's /me answers 401 to anything
      // else, so a run that gets past the probe proves the header arrived - and
      // the post-crawl re-check proves it is read again after the session has
      // been live.
      const probe = writeConfig(root, 'probe-token', [{ name: 'home', path: '/', minimum_role: 'viewer' }])
      const runU = await runDriver(root, 'probe-token', probe, baseUrl)
      check('U. the probe passes with the stored token', runU.status === 0, `status=${runU.status} ${runU.stderr}`)
      check(
        'U. every /me probe carried the stored token as a Bearer credential',
        runU.auths.length > 0 && runU.auths.every((entry) => entry.authorization === `Bearer ${STUB_TOKEN}`),
        JSON.stringify(runU.auths),
      )
      check(
        'U. the post-crawl re-check probed /me a second time',
        runU.auths.filter((entry) => entry.pathname === '/api/v1/auth/me').length === 2,
        JSON.stringify(runU.auths),
      )

      // V. Without the token in localStorage the probe fails closed: it must not
      // send an unauthenticated /me at all, and the run must not report clean.
      const noToken = writeConfig(root, 'no-token', [{ name: 'home', path: '/', minimum_role: 'viewer' }], {
        login: { path: '/login-notoken' },
      })
      const runV = await runDriver(root, 'no-token', noToken, baseUrl)
      check('V. a missing token fails the run', runV.status === 2, `status=${runV.status} ${runV.stderr}`)
      check(
        'V. the failure is a read_only_unverified no-token signature',
        signatures(runV.records).some((signature) => signature.startsWith('read_only_unverified /api/v1/auth/me no token')),
        JSON.stringify(signatures(runV.records)),
      )
      check('V. no unauthenticated /me probe was sent', runV.auths.length === 0, JSON.stringify(runV.auths))

      // I. a real 403 on an explicitly ignored read is not a finding; the same
      // 403 without the ignore IS a finding.
      const notifRoute = { name: 'notif', path: '/settings/notifications', minimum_role: 'viewer' }
      const ignored = writeConfig(root, 'ignored403', [{ ...notifRoute, ignore: ['403 GET /api/v1/notifications/in-app/preferences'] }], {
        crawl: { max_actions_per_route: 0, settle_ms: 400 },
      })
      const runI = await runDriver(root, 'ignored403', ignored, baseUrl)
      check('I. a matched 403 ignore does not fail the run', runI.status === 0, `status=${runI.status} ${runI.stderr}`)
      check(
        'I. the ignored 403 writes no error record',
        runI.records.every((record) => record.kind !== 'error' && !String(record.error_signature).includes('http_403')),
        JSON.stringify(signatures(runI.records)),
      )

      const unignored = writeConfig(root, 'unignored403', [notifRoute], { crawl: { max_actions_per_route: 0, settle_ms: 400 } })
      const runI2 = await runDriver(root, 'unignored403', unignored, baseUrl)
      check('I. the same 403 without an ignore is recorded as a finding', runI2.status === 0, `status=${runI2.status}`)
      check(
        'I. the un-ignored 403 is a finding',
        signatures(runI2.records).some((signature) => signature.startsWith('http_403')),
        JSON.stringify(signatures(runI2.records)),
      )

      // J. the click re-locates the vetted control by key, not by index: the
      // page keeps prepending denied decoys. Clicking by the stale index would
      // land on /admin/users and fail.
      const rerender = writeConfig(
        root,
        'rerender',
        [
          { name: 'rerender', path: '/proof-rerender', minimum_role: 'viewer' },
          { name: 'home', path: '/', minimum_role: 'viewer' },
        ],
        { crawl: { max_actions_per_route: 1, settle_ms: 50 } },
      )
      const runJ = await runDriver(root, 'rerender', rerender, baseUrl)
      check('J. the vetted control is clicked despite re-render', runJ.status === 0, `status=${runJ.status} ${runJ.stderr}`)
      check(
        'J. the click landed on a configured route, not a decoy',
        runJ.records.some((record) => record.action === 'click'),
        JSON.stringify(runJ.records.map((record) => `${record.action}:${record.error_signature}`)),
      )
      check(
        'J. no denied route was reached',
        signatures(runJ.records).every((signature) => !signature.startsWith('denied_route_reached')),
        JSON.stringify(signatures(runJ.records)),
      )

      // K. WebSocket denial. A page's new WebSocket() must be closed before any
      // frame: the page reports the close and never reports an open, and a
      // context that cannot deny WebSockets refuses to crawl.
      const driver = await import(pathToFileURL(DRIVER).href)
      // U. The token predicate fails closed on anything that is not a usable
      // Bearer credential, and accepts the JWT the backend actually mints.
      const tokenCases = [
        { label: 'U. no token is refused', value: null, expected: 'absent' },
        { label: 'U. a blank token is refused', value: '   ', expected: 'absent' },
        { label: 'U. a whitespace-bearing token is refused', value: 'a b', expected: 'contains whitespace' },
        { label: 'U. a token with illegal characters is refused', value: 'abc<def>', expected: 'invalid characters' },
        { label: 'U. the stored JWT is accepted', value: STUB_TOKEN, expected: '' },
      ]
      for (const { label, value, expected } of tokenCases) {
        const actual = driver.accessTokenProblem(value)
        check(label, actual === expected, `expected=${JSON.stringify(expected)} actual=${JSON.stringify(actual)}`)
      }
      const ws = writeConfig(root, 'ws', [
        { name: 'ws', path: '/proof-ws', minimum_role: 'viewer' },
        { name: 'home', path: '/', minimum_role: 'viewer' },
      ], { crawl: { max_actions_per_route: 0, settle_ms: 400 } })
      const runK = await runDriver(root, 'ws', ws, baseUrl)
      check('K. the WebSocket page still crawls', runK.status === 0, `status=${runK.status} ${runK.stderr}`)
      check('K. the page WebSocket was closed', runK.requests.includes('/proof-ws-closed'), JSON.stringify(runK.requests))
      check('K. the page WebSocket never opened', !runK.requests.includes('/proof-ws-open'), JSON.stringify(runK.requests))

      let missingApiError = ''
      try {
        driver.denyWebSockets({ routeWebSocket: undefined })
      } catch (error) {
        missingApiError = error.message
      }
      check('K. a context without routeWebSocket refuses to crawl', missingApiError.includes('routeWebSocket'), missingApiError)
      const denialCalls = []
      await driver.denyWebSockets({
        routeWebSocket: async (pattern, handler) => {
          denialCalls.push({ pattern, handler })
        },
      })
      let closedSockets = 0
      denialCalls[0]?.handler({ close: () => { closedSockets += 1 } })
      check('K. every WebSocket URL is denied', denialCalls[0]?.pattern === '**', JSON.stringify(denialCalls.map((call) => call.pattern)))
      check('K. the denial closes the socket', closedSockets === 1, String(closedSockets))

      // L. Service worker registration is refused by the blocked-worker context.
      const sw = writeConfig(root, 'sw', [
        { name: 'sw', path: '/proof-sw', minimum_role: 'viewer' },
        { name: 'home', path: '/', minimum_role: 'viewer' },
      ], { crawl: { max_actions_per_route: 0, settle_ms: 400 } })
      const runL = await runDriver(root, 'sw', sw, baseUrl)
      check('L. the service-worker page still crawls', runL.status === 0, `status=${runL.status} ${runL.stderr}`)
      check('L. serviceWorker.register() is refused', runL.requests.includes('/proof-sw-blocked'), JSON.stringify(runL.requests))
      check('L. no service worker registered', !runL.requests.includes('/proof-sw-registered'), JSON.stringify(runL.requests))

      let missingInitScript = ''
      try {
        driver.blockServiceWorkers({ addInitScript: undefined })
      } catch (error) {
        missingInitScript = error.message
      }
      check('L. a context without addInitScript refuses to crawl', missingInitScript.includes('addInitScript'), missingInitScript)
      const initScripts = []
      await driver.blockServiceWorkers({
        addInitScript: async (script) => {
          initScripts.push(script)
        },
      })
      check('L. an init script denies service workers', initScripts.length === 1, String(initScripts.length))

      // M. A page-issued mutation-shaped GET is aborted and fails the run.
      const mutationGet = writeConfig(root, 'mutation-get', [{ name: 'get', path: '/proof-get', minimum_role: 'viewer' }])
      const runM = await runDriver(root, 'mutation-get', mutationGet, baseUrl)
      check('M. a page GET on the admin API fails the run', runM.status === 2, `status=${runM.status}`)
      check(
        'M. the mutation-shaped GET is a blocked_get_request record',
        signatures(runM.records).some((signature) => signature.includes('blocked_get_request GET /api/v1/admin/users')),
        JSON.stringify(signatures(runM.records)),
      )
      check('M. the admin API request never reached the server', !runM.requests.includes('/api/v1/admin/users'), JSON.stringify(runM.requests))

      // N. A configured route's dynamic descendant is allowed and crawled, an
      // href straight to /admin is still denied by the policy, and a click that
      // redirects into /admin is still denied by the navigation check.
      const subroute = writeConfig(root, 'subroute', [{ name: 'runs', path: '/runs', minimum_role: 'viewer' }], {
        crawl: { max_actions_per_route: 2, settle_ms: 150 },
      })
      const runN = await runDriver(root, 'subroute', subroute, baseUrl)
      check('N. a link to a dynamic sub-route does not abort the run', runN.status === 0, `status=${runN.status} ${runN.stderr}`)
      check('N. the sub-route link is crawled', runN.requests.includes('/runs/123'), JSON.stringify(runN.requests))
      check(
        'N. the sub-route link is recorded as a click',
        runN.records.some((record) => record.action === 'click' && !String(record.error_signature).startsWith('denied')),
        JSON.stringify(signatures(runN.records)),
      )
      check(
        'N. a link straight to /admin is still denied by the policy',
        runN.records.some((record) => record.kind === 'skipped' && String(record.error_signature).includes('denied_route:admin')),
        JSON.stringify(signatures(runN.records)),
      )
      check(
        'N. no unexpected_redirect on the sub-route',
        signatures(runN.records).every((signature) => !signature.startsWith('unexpected_redirect')),
        JSON.stringify(signatures(runN.records)),
      )
      check('N. a descendant is on-route', driver.isOnAllowedRoute('/runs/123', ['/runs']))
      check('N. root is exact-only', !driver.isOnAllowedRoute('/settings/mcp', ['/']))
      check('N. a dot-segment escape is off-route', !driver.isOnAllowedRoute('/variants/compare/../../admin', ['/variants/compare']))

      const escape = writeConfig(
        root,
        'escape',
        [
          { name: 'escape', path: '/runs-escape', minimum_role: 'viewer' },
          { name: 'home', path: '/', minimum_role: 'viewer' },
        ],
        { crawl: { max_actions_per_route: 1, settle_ms: 150 } },
      )
      const runN2 = await runDriver(root, 'escape', escape, baseUrl)
      check('N. a click that redirects into /admin fails the run', runN2.status === 2, `status=${runN2.status}`)
      check(
        'N. the denied marker is still checked first',
        signatures(runN2.records).some((signature) => signature.startsWith('denied_route_reached /admin')),
        JSON.stringify(signatures(runN2.records)),
      )

      // X. The crawl is the viewer-visible navigation plus the configured
      // seed. The shell links /extra (a real route), /admin (denied),
      // //example.test/outside (another origin) and /logout (session side
      // effect): only /extra may be discovered and crawled, and it is NOT a
      // configured route, so the post-click allowlist has to accept it.
      const navDiscovery = writeConfig(root, 'nav-discovery', [{ name: 'nav-shell', path: '/nav-shell', minimum_role: 'viewer' }], {
        login: { path: '/login-nav' },
        crawl: { max_actions_per_route: 3, settle_ms: 100 },
      })
      const runX = await runDriver(root, 'nav-discovery', navDiscovery, baseUrl)
      const discoveryLine = runX.stdout.split('\n').find((line) => line.startsWith('discovered routes')) || ''
      check('X. a shell with a discovered route crawls clean', runX.status === 0, `status=${runX.status} ${runX.stderr}`)
      check('X. the nav link to /extra is crawled', runX.requests.includes('/extra'), JSON.stringify(runX.requests))
      check(
        'X. the discovered route is crawled as a route of its own',
        runX.records.some((record) => record.route === '/extra' && record.action === 'navigate' && record.kind === 'ok'),
        JSON.stringify(runX.records.map((record) => `${record.route}:${record.action}:${record.kind}:${record.selector}`)),
      )
      check('X. the nav link to /admin is not crawled', !runX.requests.includes('/admin'), JSON.stringify(runX.requests))
      check(
        'X. the discovery line names /extra and never /admin',
        discoveryLine.includes('/extra') && !discoveryLine.includes('/admin') && !discoveryLine.includes('example.test'),
        discoveryLine,
      )
      check(
        'X. the discovered routes are recorded in the run evidence',
        runX.records.some((record) => Array.isArray(record.discovered_routes) && record.discovered_routes.includes('/extra')),
        JSON.stringify(runX.records.filter((record) => Array.isArray(record.discovered_routes))),
      )
      check(
        'X. a discovered route is accepted by the post-click allowlist',
        driver.isOnAllowedRoute('/extra', ['/nav-shell', '/extra']) && !driver.isOnAllowedRoute('/extra', ['/nav-shell']),
        JSON.stringify(driver.allowedRoutePaths([{ path: '/nav-shell' }, { path: '/extra' }])),
      )
      check(
        'X. a path outside the crawl routes is still rejected',
        !driver.isOnAllowedRoute('/not-a-route', ['/nav-shell', '/extra']),
      )
      const normalised = driver.normaliseDiscoveredRoutes(
        ['/extra', '/admin', '//example.test/outside', '/logout', '/api/v1/admin/users', '/extra', '/extra/'],
        { baseUrl: 'http://127.0.0.1:1' },
      )
      check(
        'X. host, denied and side-effect links are dropped and duplicates collapse',
        JSON.stringify(normalised) === JSON.stringify(['/extra']),
        JSON.stringify(normalised),
      )
      const merged = driver.mergeCrawlRoutes([{ name: 'seed', path: '/nav-shell' }], ['/nav-shell', '/extra'])
      check(
        'X. the crawl list is the config first, then discovery, deduped',
        JSON.stringify(merged.map((route) => route.path)) === JSON.stringify(['/nav-shell', '/extra']),
        JSON.stringify(merged.map((route) => route.path)),
      )

      // Y. A configured route the viewer cannot open is not a failure: the app
      // redirects it to a route the viewer CAN open, which is recorded as a
      // driver skip. A configured route that DOES load is still crawled.
      const viewerBlocked = writeConfig(
        root,
        'viewer-blocked',
        [
          { name: 'viewer-blocked', path: '/proof-viewer-blocked', minimum_role: 'viewer' },
          { name: 'home', path: '/', minimum_role: 'viewer' },
        ],
        { crawl: { max_actions_per_route: 0, settle_ms: 100 } },
      )
      const runY = await runDriver(root, 'viewer-blocked', viewerBlocked, baseUrl)
      check('Y. a viewer-inaccessible configured route does not fail the run', runY.status === 0, `status=${runY.status} ${runY.stderr}`)
      check(
        'Y. the access-control redirect is recorded as a driver skip',
        runY.records.some(
          (record) =>
            record.kind === 'skipped' &&
            record.skipped_by === 'driver' &&
            String(record.error_signature).startsWith('skipped: viewer_inaccessible_redirect /proof-viewer-blocked -> /'),
        ),
        JSON.stringify(signatures(runY.records)),
      )
      check(
        'Y. a configured route that does load is still crawled',
        runY.records.some((record) => record.route === '/' && record.action === 'navigate' && record.kind === 'ok'),
        JSON.stringify(runY.records.map((record) => `${record.route}:${record.action}:${record.kind}`)),
      )
      check(
        'Y. the tolerated redirect writes no unexpected_redirect',
        !signatures(runY.records).some((signature) => signature.startsWith('unexpected_redirect')),
        JSON.stringify(signatures(runY.records)),
      )

      // Z1. A configured route landing on the app's access-denied page
      // (/locked) is the same access control as Y, expressed differently: a
      // driver skip, no unexpected_redirect, and the run does not fail. A
      // /login bounce is still fatal - the tolerance is scoped to /locked and
      // the login guard runs first.
      const locked = writeConfig(root, 'locked', [{ name: 'locked', path: '/proof-locked', minimum_role: 'viewer' }], {
        crawl: { max_actions_per_route: 0, settle_ms: 100 },
      })
      const runZ = await runDriver(root, 'locked', locked, baseUrl)
      check('Z. a configured route that lands on /locked does not fail the run', runZ.status === 0, `status=${runZ.status} ${runZ.stderr}`)
      check(
        'Z. the /locked landing is recorded as a driver skip',
        runZ.records.some(
          (record) =>
            record.kind === 'skipped' &&
            record.skipped_by === 'driver' &&
            record.error_signature === 'skipped: viewer_inaccessible_redirect /proof-locked -> /locked',
        ),
        JSON.stringify(signatures(runZ.records)),
      )
      check('Z. the /locked landing is not an unexpected_redirect', !signatures(runZ.records).some((signature) => signature.startsWith('unexpected_redirect')), JSON.stringify(signatures(runZ.records)))
      check('Z. the app really served /locked', runZ.requests.includes('/locked'), JSON.stringify(runZ.requests))
      check(
        'Z. a /login bounce is still fatal alongside the /locked tolerance',
        runC.status === 2 && signatures(runC.records).some((signature) => signature.startsWith('unexpected_redirect /proof-redirect -> /login')),
        `runC.status=${runC.status} ${JSON.stringify(signatures(runC.records))}`,
      )

      // Z2. Discovery reads a plain a[href^="/"] nav link OUTSIDE <nav>,
      // <aside> and role="navigation": binding discovery to those containers
      // found nothing on the real shell.
      const plain = writeConfig(root, 'plain-discovery', [{ name: 'plain-shell', path: '/plain-shell', minimum_role: 'viewer' }], {
        login: { path: '/login-plain' },
        crawl: { max_actions_per_route: 0, settle_ms: 100 },
      })
      const runZ2 = await runDriver(root, 'plain-discovery', plain, baseUrl)
      const plainDiscoveryLine = runZ2.stdout.split('\n').find((line) => line.startsWith('discovered routes')) || ''
      check('Z. a shell with a plain nav link crawls clean', runZ2.status === 0, `status=${runZ2.status} ${runZ2.stderr}`)
      check('Z. discovery finds the plain a[href^="/"] link', plainDiscoveryLine.includes('/plain-until'), plainDiscoveryLine)
      check('Z. the plain nav link is crawled', runZ2.requests.includes('/plain-until'), JSON.stringify(runZ2.requests))
      check(
        'Z. the plain nav link is crawled as a route of its own',
        runZ2.records.some((record) => record.route === '/plain-until' && record.action === 'navigate' && record.kind === 'ok'),
        JSON.stringify(runZ2.records.map((record) => `${record.route}:${record.action}:${record.kind}`)),
      )

      // S. The declared GET allowlist lifts the admin-API prefix deny for ONE
      // exact path - the public tiers/pricing read the login page performs
      // before authentication - and nothing else: the same allowlist leaves
      // /api/v1/admin/users and every longer path under it denied, a non-GET
      // is untouched, and a destructive path segment is still refused.
      const allowlist = { allowed_get_paths: ['/api/v1/admin/tiers'] }
      const allowedGet = writeConfig(root, 'allowed-get', [{ name: 'get', path: '/proof-get-allowed', minimum_role: 'viewer' }], {
        guard: allowlist,
      })
      const runS = await runDriver(root, 'allowed-get', allowedGet, baseUrl)
      check('S. an allowlisted mutation-shaped GET does not fail the run', runS.status === 0, `status=${runS.status} ${runS.stderr}`)
      check(
        'S. no blocked_get_request is recorded for the allowlisted path',
        !signatures(runS.records).some((signature) => signature.includes('blocked_get_request GET /api/v1/admin/tiers')),
        JSON.stringify(signatures(runS.records)),
      )
      check('S. the allowlisted read reached the server', runS.requests.includes('/api/v1/admin/tiers'), JSON.stringify(runS.requests))

      // Negative control: the SAME read with no allowlist entry is denied, so it
      // is the declared allowlist that lifts the deny and nothing else.
      const undeclared = writeConfig(root, 'undeclared-get', [{ name: 'get', path: '/proof-get-allowed', minimum_role: 'viewer' }], {
        guard: { allowed_get_paths: [] },
      })
      const runS2 = await runDriver(root, 'undeclared-get', undeclared, baseUrl)
      check('S. the same read without the config entry fails the run', runS2.status === 2, `status=${runS2.status}`)
      check(
        'S. the undeclared read is a blocked_get_request record',
        signatures(runS2.records).some((signature) => signature.includes('blocked_get_request GET /api/v1/admin/tiers')),
        JSON.stringify(signatures(runS2.records)),
      )
      check('S. the undeclared read never reached the server', !runS2.requests.includes('/api/v1/admin/tiers'), JSON.stringify(runS2.requests))

      // The SAME allowlist, a request for a different admin path: still denied.
      const stillDenied = writeConfig(root, 'allowed-get-users', [{ name: 'get', path: '/proof-get', minimum_role: 'viewer' }], {
        guard: allowlist,
      })
      const runT = await runDriver(root, 'allowed-get-users', stillDenied, baseUrl)
      check('T. /api/v1/admin/users still fails the run with the allowlist in place', runT.status === 2, `status=${runT.status}`)
      check(
        'T. /api/v1/admin/users is a blocked_get_request record',
        signatures(runT.records).some((signature) => signature.includes('blocked_get_request GET /api/v1/admin/users')),
        JSON.stringify(signatures(runT.records)),
      )
      check(
        'T. the blocked admin-users request never reached the server',
        !runT.requests.includes('/api/v1/admin/users'),
        JSON.stringify(runT.requests),
      )

      // The predicate is exact-path and normalised, and it never narrows the
      // path-segment deny. The deny list itself comes from the real policy.
      const policy = driver.safetyPolicy()
      const predicateCases = [
        { label: 'S. the declared allowlist lifts the prefix deny for the exact path', path: '/api/v1/admin/tiers', allowed: allowlist.allowed_get_paths, expected: null },
        { label: 'S. the allowlist is matched on the decoded path', path: '/api/v1/%61dmin/tiers', allowed: allowlist.allowed_get_paths, expected: null },
        { label: 'S. a longer path under an allowlisted one is still denied', path: '/api/v1/admin/tiers/secret', allowed: allowlist.allowed_get_paths, expected: 'denied_get_prefix:/api/v1/admin/' },
        { label: 'T. /api/v1/admin/users is still denied by the same allowlist', path: '/api/v1/admin/users', allowed: allowlist.allowed_get_paths, expected: 'denied_get_prefix:/api/v1/admin/' },
        { label: 'T. declaring an allowed path never narrows the destructive-segment deny', path: '/api/v1/runs/delete', allowed: ['/api/v1/runs/delete'], expected: 'denied_get_segment:delete' },
      ]
      for (const { label, path, allowed, expected } of predicateCases) {
        const actual = driver.mutationGetReason(path, policy, allowed)
        check(label, actual === expected, `expected=${JSON.stringify(expected)} actual=${JSON.stringify(actual)}`)
      }
      const fallback = driver.resolveAllowedGetPaths({})
      check(
        'S. a config without the key falls back to the built-in allowlist',
        JSON.stringify(fallback) === JSON.stringify(['/api/v1/admin/tiers']),
        JSON.stringify(fallback),
      )

      // W. The ONE declared write. The app saves the signed-in user's own UI
      // preference on route load with `PUT /api/v1/me/settings`; without the
      // exemption the guard aborts it and the explorer can never crawl. It must
      // pass, be recorded as an allowed self-preference write, and reach the
      // server. The exemption is exact on BOTH halves: a `POST` on the same
      // path and a `PUT` to another path stay aborted and fail the run.
      const allowedWrite = { allowed_write_paths: ['PUT /api/v1/me/settings'] }
      const selfPreference = writeConfig(
        root,
        'self-preference',
        [{ name: 'prefs', path: '/proof-self-preference', minimum_role: 'viewer' }],
        { guard: allowedWrite },
      )
      const runW = await runDriver(root, 'self-preference', selfPreference, baseUrl)
      check('W. the declared self-preference PUT does not fail the run', runW.status === 0, `status=${runW.status} ${runW.stderr}`)
      const allowedWriteRecord = runW.records.find((record) =>
        String(record.error_signature).startsWith('allowed_write_request PUT /api/v1/me/settings'),
      )
      check(
        'W. the allowed write is recorded as an allowed self-preference write',
        Boolean(allowedWriteRecord) &&
          allowedWriteRecord.kind === 'ok' &&
          String(allowedWriteRecord.network).includes('self-preference'),
        JSON.stringify(runW.records.map((record) => `${record.kind}:${record.error_signature}`)),
      )
      check(
        'W. no blocked_write_request is recorded for the allowed path',
        !signatures(runW.records).some((signature) => signature.includes('blocked_write_request PUT /api/v1/me/settings')),
        JSON.stringify(signatures(runW.records)),
      )
      check('W. the allowed write reached the server', runW.requests.includes('/api/v1/me/settings'), JSON.stringify(runW.requests))

      // Method-exact: the SAME path with a POST is still aborted.
      const postSelfPreference = writeConfig(
        root,
        'post-self-preference',
        [{ name: 'prefs', path: '/proof-post-self-preference', minimum_role: 'viewer' }],
        { guard: allowedWrite },
      )
      const runW2 = await runDriver(root, 'post-self-preference', postSelfPreference, baseUrl)
      check('W. a POST on the allowed path still fails the run', runW2.status === 2, `status=${runW2.status}`)
      check(
        'W. POST /api/v1/me/settings is a blocked_write_request record',
        signatures(runW2.records).some((signature) => signature.includes('blocked_write_request POST /api/v1/me/settings')),
        JSON.stringify(signatures(runW2.records)),
      )
      check(
        'W. the blocked POST never reached the server',
        !runW2.requests.includes('/api/v1/me/settings'),
        JSON.stringify(runW2.requests),
      )

      // Path-exact: the SAME method on another path is still aborted.
      const putOther = writeConfig(
        root,
        'put-other',
        [{ name: 'other', path: '/proof-put-other', minimum_role: 'viewer' }],
        { guard: allowedWrite },
      )
      const runW3 = await runDriver(root, 'put-other', putOther, baseUrl)
      check('W. a PUT to another path still fails the run', runW3.status === 2, `status=${runW3.status}`)
      check(
        'W. PUT /api/v1/runs/x is a blocked_write_request record',
        signatures(runW3.records).some((signature) => signature.includes('blocked_write_request PUT /api/v1/runs/x')),
        JSON.stringify(signatures(runW3.records)),
      )
      check(
        'W. the blocked PUT never reached the server',
        !runW3.requests.includes('/api/v1/runs/x'),
        JSON.stringify(runW3.requests),
      )

      // Fail closed at load: a malformed entry is refused, never skipped.
      const malformedEntries = [
        '/api/v1/me/settings',
        'put /api/v1/me/settings',
        'FETCH /api/v1/me/settings',
        'PUT me/settings',
        'PUT /api/v1/*/settings',
        'PUT /api/v1/../settings',
        'PUT /api/v1/me/settings extra',
      ]
      for (const entry of malformedEntries) {
        check(
          `W. a malformed allowlist entry is refused: ${entry}`,
          driver.parseAllowedWritePath(entry) === null,
          JSON.stringify(driver.parseAllowedWritePath(entry)),
        )
      }
      const badWrite = writeConfig(root, 'bad-write', [{ name: 'home', path: '/', minimum_role: 'viewer' }], {
        guard: { allowed_write_paths: ['PUT /api/v1/*/settings'] },
      })
      const runW4 = await runDriver(root, 'bad-write', badWrite, baseUrl)
      check(
        'W. a wildcard allowlist entry fails the run at load',
        runW4.status === 2 && runW4.stderr.includes('allowed_write_paths'),
        `status=${runW4.status} ${runW4.stderr.trim()}`,
      )
      check('W. no evidence was written for the bad config', runW4.records.length === 0, JSON.stringify(signatures(runW4.records)))

      check(
        'W. the predicate matches the declared method and path',
        driver.isAllowedWritePath('PUT', '/api/v1/me/settings', allowedWrite.allowed_write_paths),
      )
      check(
        'W. the predicate is method-exact',
        !driver.isAllowedWritePath('POST', '/api/v1/me/settings', allowedWrite.allowed_write_paths),
      )
      check(
        'W. the predicate is path-exact',
        !driver.isAllowedWritePath('PUT', '/api/v1/runs/x', allowedWrite.allowed_write_paths),
      )
      check(
        'W. a config without the key has an EMPTY write allowlist (fail closed)',
        JSON.stringify(driver.resolveAllowedWritePaths({})) === JSON.stringify([]),
        JSON.stringify(driver.resolveAllowedWritePaths({})),
      )

      // A config that DECLARES a destructive API write must still not let it
      // reach the server: `runs` is the plural of the denied `run` verb, so the
      // write gate refuses the plural resource segment, not only the singular.
      const declaredDestructive = writeConfig(
        root,
        'declared-destructive-write',
        [{ name: 'other', path: '/proof-put-other', minimum_role: 'viewer' }],
        { guard: { allowed_write_paths: ['PUT /api/v1/runs/x'] } },
      )
      const runW5 = await runDriver(root, 'declared-destructive-write', declaredDestructive, baseUrl)
      check('W. a declared destructive API write fails the run', runW5.status === 2, `status=${runW5.status} ${runW5.stderr}`)
      check(
        'W. the declared destructive write is a blocked_write_request record',
        signatures(runW5.records).some((signature) => signature.includes('blocked_write_request PUT /api/v1/runs/x')),
        JSON.stringify(signatures(runW5.records)),
      )
      check(
        'W. the declared destructive write never reached the server',
        !runW5.requests.includes('/api/v1/runs/x'),
        JSON.stringify(runW5.requests),
      )
      const destructiveWriteReason = driver.mutationGetReason('/api/v1/runs/x', policy, [], { method: 'PUT' })
      check(
        'W. the write gate denies the plural destructive API segment',
        destructiveWriteReason === 'denied_get_segment:run',
        JSON.stringify(destructiveWriteReason),
      )
      check(
        'W. the same plural resource is still a normal GET read',
        driver.mutationGetReason('/api/v1/runs/x', policy, []) === null &&
          driver.mutationGetReason('/api/v1/runs', policy, []) === null,
        JSON.stringify({
          detail: driver.mutationGetReason('/api/v1/runs/x', policy, []),
          collection: driver.mutationGetReason('/api/v1/runs', policy, []),
        }),
      )

      // R. A one-time token in the ROUTE must be redacted. The navigation
      // crawler records the URL it visited, and a discovered /verify/<token>
      // link would otherwise leak the token into the evidence, the store and
      // the issue body. The driver redacts it here; the Python intake redacts
      // it again. The record also carries the schema version the driver was
      // told to write.
      const recordCtx = {
        args: { runId: 'proof', buildSha: 'proof', environment: 'stub', schemaVersion: driver.SCHEMA_VERSION },
        nextStep: () => 1,
      }
      const secretRoute = driver.buildRecord(recordCtx, {
        kind: 'ok',
        route: '/verify/SUPER-SECRET-TOKEN-123',
        action: 'navigate',
        selector: '/verify/SUPER-SECRET-TOKEN-123',
      })
      check(
        'R. a one-time token in the route is redacted by the driver',
        secretRoute.route === '/verify/[REDACTED]' && !JSON.stringify(secretRoute).includes('SUPER-SECRET-TOKEN-123'),
        JSON.stringify(secretRoute),
      )
      check(
        'R. the driver stamps the schema version it was handed',
        secretRoute.schema_version === driver.SCHEMA_VERSION,
        String(secretRoute.schema_version),
      )

      // The navigation assert must compare the ORIGIN as well as the path: a
      // redirect to another host can land on an allowed-looking path.
      check(
        'R. a same-origin URL is the target origin',
        driver.isTargetOrigin('https://control.farna.dev/runs', 'https://control.farna.dev'),
      )
      check(
        'R. another origin is not the target origin',
        !driver.isTargetOrigin('https://evil.example/runs', 'https://control.farna.dev'),
      )

      // O. A login page that throws is flushed for the login route (not
      // discarded) and fails the run.
      const loginThrow = writeConfig(root, 'login-throw', [{ name: 'home', path: '/', minimum_role: 'viewer' }], {
        login: { path: '/login-throw' },
      })
      const runO = await runDriver(root, 'login-throw', loginThrow, baseUrl)
      const loginErrors = runO.records.filter((record) => record.kind === 'error')
      check('O. a throwing login page fails the run', runO.status === 2, `status=${runO.status}`)
      check(
        'O. the login page error is an error record',
        loginErrors.some((record) => record.route === '/login-throw' && String(record.error_signature).startsWith('pageerror:')),
        JSON.stringify(loginErrors.map((record) => `${record.route}:${record.error_signature}`)),
      )
      check(
        'O. the flushed login error carries its screenshot',
        loginErrors.every((record) => Boolean(record.screenshot)),
        JSON.stringify(loginErrors.map((record) => record.screenshot)),
      )

      // P. A captured error whose screenshot cannot be written fails the run:
      // the record would be schema-rejected, the store would see nothing and
      // the workflow would be green.
      const brokenShots = join(root, 'not-a-directory')
      writeFileSync(brokenShots, 'this path is a file, so mkdir fails under it')
      const noShots = writeConfig(root, 'no-shots', [{ name: 'post', path: '/proof-post', minimum_role: 'viewer' }])
      const runP = await runDriver(root, 'no-shots', noShots, baseUrl, { screenshots: join(brokenShots, 'shots') })
      const unwritten = runP.records.filter((record) => record.kind === 'error')
      check('P. a captured error with no screenshot fails the run', runP.status === 2, `status=${runP.status}`)
      check(
        'P. the failure names the screenshot',
        runP.stderr.includes('screenshot_capture_failed'),
        runP.stderr.trim(),
      )
      check(
        'P. the error was still written with an empty screenshot',
        unwritten.length > 0 && unwritten.every((record) => record.screenshot === ''),
        JSON.stringify(unwritten.map((record) => ({ signature: record.error_signature, screenshot: record.screenshot }))),
      )

      // Q. A Playwright without routeWebSocket exits 2 end to end: the loader
      // shim hands the driver a context that cannot deny WebSockets.
      const shim = join(root, 'no-websocket-api.cjs')
      writeFileSync(
        shim,
        [
          "const Module = require('module')",
          'const original = Module._load',
          'Module._load = function (request, ...rest) {',
          "  if (request === '@playwright/test' || request === 'playwright') {",
          '    return {',
          '      chromium: {',
          '        launch: async () => ({',
          '          newContext: async () => ({ addInitScript: async () => {}, newPage: async () => ({}) }),',
          '          close: async () => {},',
          '        }),',
          '      },',
          '    }',
          '  }',
          '  return original.call(this, request, ...rest)',
          '}',
          '',
        ].join('\n'),
      )
      const noApi = writeConfig(root, 'no-ws-api', [{ name: 'home', path: '/', minimum_role: 'viewer' }])
      const runQ = await runDriver(root, 'no-ws-api', noApi, baseUrl, { nodeArgs: ['--require', shim] })
      check('Q. a Playwright without routeWebSocket exits 2', runQ.status === 2, `status=${runQ.status} ${runQ.stderr}`)
      check('Q. the failure names routeWebSocket', runQ.stderr.includes('routeWebSocket'), runQ.stderr.trim())

      // R. A login-page error is flushed (never discarded) and fails the run;
      // the matching login.ignore pattern is the only thing that drops it.
      const loginNoise = writeConfig(root, 'login-noise', [{ name: 'home', path: '/', minimum_role: 'viewer' }], {
        login: { path: '/login-noise' },
      })
      const runR = await runDriver(root, 'login-noise', loginNoise, baseUrl)
      const noiseRecords = runR.records.filter((record) => String(record.error_signature).startsWith('http_401') && String(record.error_signature).includes('/api/v1/login-noise'))
      check('R. a login-page 401 fails the run', runR.status === 2, `status=${runR.status}`)
      check('R. the login-page 401 is an error record', noiseRecords.length > 0, JSON.stringify(signatures(runR.records)))
      check('R. the failure names the login step', runR.stderr.includes('the login step captured'), runR.stderr.trim())

      const loginIgnored = writeConfig(root, 'login-noise-ignored', [{ name: 'home', path: '/', minimum_role: 'viewer' }], {
        login: { path: '/login-noise', ignore: ['401 GET /api/v1/login-noise'] },
      })
      const runR2 = await runDriver(root, 'login-noise-ignored', loginIgnored, baseUrl)
      check('R. the same 401 with a login.ignore pattern does not fail', runR2.status === 0, `status=${runR2.status} ${runR2.stderr}`)
      check(
        'R. the ignored login 401 writes no error record',
        runR2.records.every(
          (record) => !(String(record.error_signature).startsWith('http_401') && String(record.error_signature).includes('/api/v1/login-noise')),
        ),
        JSON.stringify(signatures(runR2.records)),
      )
    } finally {
      server.closeAllConnections?.()
      server.close()
    }
    if (failures.length > 0) {
      process.stdout.write(`\n${failures.length} proof(s) failed\n`)
      return 1
    }
    process.stdout.write('\nall runtime proofs held\n')
    return 0
  })
}

main()
  .then((code) => process.exit(code))
  .catch((error) => {
    process.stderr.write(`proof harness failed: ${error.stack || error.message}\n`)
    process.exit(1)
  })
