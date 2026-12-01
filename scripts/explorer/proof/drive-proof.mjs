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
 *
 * Usage: node scripts/explorer/proof/drive-proof.mjs
 * Exit code 0 = every proof held; 1 = a proof failed.
 */

import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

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

const LOGIN_FORM = `
    <form id="f"><input data-testid="login-email"><input data-testid="login-password" type="password">
    <button data-testid="login-submit">Sign in</button></form>
    <script>
      document.getElementById('f').addEventListener('submit', async (event) => {
        event.preventDefault()
        await fetch('/api/v1/auth/login', {method: 'POST', headers: {'content-type': 'application/json'}, body: '{}'})
        window.location.href = 'NEXT'
      })
      document.querySelector('[data-testid="login-submit"]').addEventListener('click', (event) => {
        event.preventDefault()
        document.getElementById('f').dispatchEvent(new Event('submit'))
      })
    </script>`

const pages = {
  '/login': `<!doctype html><html><body>${LOGIN_FORM.replace('NEXT', '/dashboard')}</body></html>`,
  // A login page that also POSTs a write the moment it loads: with the guard
  // installed AFTER login this POST would reach the server before the guard is
  // live. The run must fail.
  '/login-pre': `<!doctype html><html><body>${LOGIN_FORM.replace('NEXT', '/')}
    <script>fetch('/api/v1/proof-write', {method: 'POST', body: '{}'}).catch(() => {})</script>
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
  '/runs': '<!doctype html><html><body><h1>Runs list page with enough body text to pass the blank-page check.</h1></body></html>',
  '/proof-post': `<!doctype html><html><body>
    <h1>Post proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/runs', {method: 'POST', body: '{}'})</script></body></html>`,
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


function startServer() {
  const server = createServer((request, response) => {
    const url = new URL(request.url, 'http://127.0.0.1')
    if (url.pathname === '/api/v1/auth/login' && request.method === 'POST') {
      response.writeHead(200, { 'content-type': 'application/json', 'set-cookie': 'modulo_session=stub; Path=/' })
      response.end('{"access_token":"stub"}')
      return
    }
    if (url.pathname === '/api/v1/auth/me') {
      response.writeHead(200, { 'content-type': 'application/json' })
      response.end('{"id":"stub","email":"stub@example.test","org_role":"viewer","is_system_admin":false}')
      return
    }
    if (url.pathname === '/api/v1/auth/me-admin') {
      // A viewer role, but a system admin: authorises writes independently.
      response.writeHead(200, { 'content-type': 'application/json' })
      response.end('{"id":"stub","email":"stub@example.test","org_role":"viewer","is_system_admin":true}')
      return
    }
    if (url.pathname === '/api/v1/notifications/in-app/preferences') {
      response.writeHead(403, { 'content-type': 'application/json' })
      response.end('{"detail":"forbidden for viewers"}')
      return
    }
    if (url.pathname === '/api/v1/proof-write' && request.method === 'POST') {
      response.writeHead(201, { 'content-type': 'application/json' })
      response.end('{"written":true}')
      return
    }
    if (url.pathname === '/proof-redirect') {
      response.writeHead(302, { location: '/login' })
      response.end()
      return
    }
    if (url.pathname === '/proof-denied') {
      response.writeHead(302, { location: '/admin/users' })
      response.end()
      return
    }
    if (url.pathname === '/admin/users') {
      response.writeHead(200, { 'content-type': 'text/html' })
      response.end('<html><body><h1>Admin users page with enough body text to pass the blank-page check.</h1></body></html>')
      return
    }
    const body = pages[url.pathname]
    if (body === undefined) {
      response.writeHead(404, { 'content-type': 'text/html' })
      response.end('<html><body>not found</body></html>')
      return
    }
    response.writeHead(200, { 'content-type': 'text/html' })
    response.end(body)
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
function runDriver(root, name, configPath, baseUrl) {
  const out = join(root, `${name}.jsonl`)
  return new Promise((resolveRun) => {
    const child = spawn(
      process.execPath,
      [DRIVER, '--config', configPath, '--out', out, '--screenshots', join(root, `${name}-shots`), '--base-url', baseUrl, '--run-id', name],
      {
        env: { ...process.env, EXPLORER_EMAIL: 'stub@example.test', EXPLORER_PASSWORD: 'stub' },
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
      resolveRun({ status, stderr, stdout, records })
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
