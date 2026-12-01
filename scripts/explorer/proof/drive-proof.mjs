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

const pages = {
  '/login': `<!doctype html><html><body>
    <form id="f"><input data-testid="login-email"><input data-testid="login-password" type="password">
    <button data-testid="login-submit">Sign in</button></form>
    <script>
      document.getElementById('f').addEventListener('submit', async (event) => {
        event.preventDefault()
        await fetch('/api/v1/auth/login', {method: 'POST', headers: {'content-type': 'application/json'}, body: '{}'})
        window.location.href = '/dashboard'
      })
      document.querySelector('[data-testid="login-submit"]').addEventListener('click', (event) => {
        event.preventDefault()
        document.getElementById('f').dispatchEvent(new Event('submit'))
      })
    </script></body></html>`,
  '/dashboard': `<!doctype html><html><body>
    <main><h1>Dashboard page with enough body text to pass the blank-page check.</h1>
    <a href="/runs">Runs</a>
    <a href="/"><span>Open evidence</span></a>
    <a href="/logout">Sign out</a>
    <a href="/runs"><span></span></a>
    <button aria-label="Options">Delete report</button>
    <button>Untitled action</button>
    </main></body></html>`,
  '/runs': '<!doctype html><html><body><h1>Runs list page with enough body text to pass the blank-page check.</h1></body></html>',
  '/proof-post': `<!doctype html><html><body>
    <h1>Post proof page with enough body text to pass the blank-page check.</h1>
    <script>fetch('/api/v1/runs', {method: 'POST', body: '{}'})</script></body></html>`,
  '/proof-denied': '',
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
      response.end('{"id":"stub","email":"stub@example.test","org_role":"viewer"}')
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

function writeConfig(root, name, routes) {
  const config = {
    target: { base_url: 'http://127.0.0.1:1', environment: 'stub' },
    login: {
      path: '/login',
      email_selector: '[data-testid="login-email"]',
      password_selector: '[data-testid="login-password"]',
      submit_selector: '[data-testid="login-submit"]',
    },
    auth: { verify_endpoint: '/api/v1/auth/me', role_field: 'org_role', read_only_role: 'viewer' },
    routes,
    crawl: { max_actions_per_route: 4, settle_ms: 50, action_timeout_ms: 2000, min_body_text: 10 },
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
      const happy = writeConfig(root, 'happy', [{ name: 'dashboard', path: '/dashboard', minimum_role: 'viewer' }])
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
