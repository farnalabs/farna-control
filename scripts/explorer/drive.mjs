#!/usr/bin/env node
/**
 * FAR-2707 - deterministic read-only Playwright driver for the nightly explorer.
 *
 * This is the driver that ships. It logs in ONCE with EXPLORER_EMAIL /
 * EXPLORER_PASSWORD, visits every route in configs/nightly-explorer.json, and
 * clicks only the controls returned by scripts/explorer/safety.py.
 *
 * The safety seam is not re-implemented here: for every page the candidate
 * controls are sent to `python scripts/explorer/safety.py --plan` and only the
 * entries in the plan's `click` array are ever clicked. Denied entries are
 * recorded as `skipped` with the reason and never touched.
 *
 * It captures console errors, page errors, failed requests (>= 400), visible
 * error toasts/banners and blank/error pages, and writes redacted raw JSONL:
 * run_id, build_sha, environment, route, action, selector, step, timestamp,
 * error_signature, screenshot, console, network, kind.
 *
 * Cookies, authorization headers, Bearer/JWT tokens and query tokens are
 * redacted BEFORE a record is written. scripts/explorer/evidence.py redacts a
 * second time at intake, so a bug here cannot leak a credential into the store.
 *
 * Exit codes: 0 = crawl completed; 2 = configuration, Playwright or login
 * failure (a crawl that could not start is never reported as clean).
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

const QUERY_SECRET = /([?&](?:token|access_token|refresh_token|id_token|api_key|apikey|key|secret|password|passwd|code|session|sessionid|jwt|signature|sig)=)[^&#\s"']+/gi
const ASSIGN_SECRET = /\b(token|access_token|refresh_token|id_token|api_key|apikey|secret|password|passwd|session|sessionid|jwt|signature|sig)=[^&\s"']+/gi
const AUTH_HEADER = /\b(authorization|proxy-authorization|x-api-key|x-auth-token)\s*:\s*[^\r\n]+/gi
const COOKIE_HEADER = /\b(set-cookie|cookie)\s*:\s*[^\r\n]+/gi
const USERINFO = /\b(https?:\/\/)[^/\s:@]+:[^/\s@]+@/gi
const BEARER = /\bBearer\s+[A-Za-z0-9._~+/=-]+/gi
const JWT = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g

/** Redact credentials and tokenised query parameters from arbitrary text. */
export function redactText(value) {
  if (!value) return ''
  return String(value)
    .replace(AUTH_HEADER, (match) => `${match.split(':')[0]}: [REDACTED]`)
    .replace(COOKIE_HEADER, (match) => `${match.split(':')[0]}: [REDACTED]`)
    .replace(USERINFO, '$1[REDACTED]@')
    .replace(BEARER, 'Bearer [REDACTED]')
    .replace(JWT, '[REDACTED_JWT]')
    .replace(QUERY_SECRET, '$1[REDACTED]')
    .replace(ASSIGN_SECRET, '$1=[REDACTED]')
}

/** Redact a URL while keeping its path (the useful part of network evidence). */
export function redactUrl(value) {
  return redactText(value)
}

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
      case '--list-routes': args.listRoutes = true; break
      default: throw new Error(`unknown argument: ${token}`)
    }
  }
  return args
}

function loadConfig(path) {
  const config = JSON.parse(readFileSync(path, 'utf8'))
  if (!config.target || typeof config.target.base_url !== 'string') throw new Error('config.target.base_url is required')
  if (!Array.isArray(config.routes) || config.routes.length === 0) throw new Error('config.routes must be a non-empty array')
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

/** Ask safety.py to split candidates into click / skipped. Never re-implemented here. */
export function safetyPlan(route, controls) {
  const output = execFileSync(pythonBinary(), [SAFETY_SCRIPT, '--plan'], {
    input: JSON.stringify({ route, controls }),
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
  })
  return JSON.parse(output)
}

function slug(value) {
  return String(value || 'route')
    .replace(/^\//, '')
    .replace(/[^a-zA-Z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60) || 'root'
}

function makeContext(args, outPath, screenshotDir) {
  let step = 0
  return {
    args,
    outPath,
    screenshotDir,
    pending: [],
    nextStep() {
      step += 1
      return step
    },
    emit(record) {
      appendFileSync(outPath, `${JSON.stringify(record)}\n`)
    },
  }
}

function buildRecord(ctx, { kind, route, action, selector, signature, screenshot = '', consoleExcerpt = '', networkExcerpt = '' }) {
  return {
    schema_version: 1,
    run_id: ctx.args.runId,
    build_sha: ctx.args.buildSha,
    environment: ctx.args.environment,
    route,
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
}

function isIgnoredUrl(url, config) {
  const patterns = config?.crawl?.ignore_url_patterns || []
  const lower = String(url).toLowerCase()
  return patterns.some((pattern) => lower.includes(String(pattern).toLowerCase()))
}

function attachCapture(page, ctx) {
  const push = (event) => ctx.pending.push(event)
  page.on('console', (message) => {
    if (message.type() === 'error') push({ signature: message.text(), console: message.text() })
  })
  page.on('pageerror', (error) => push({ signature: `pageerror: ${error.message}`, console: error.stack || '' }))
  page.on('requestfailed', (request) => {
    if (isIgnoredUrl(request.url(), ctx.args.config)) return
    const url = redactUrl(request.url())
    push({ signature: `requestfailed ${request.method()} ${url}`, network: `failed: ${request.method()} ${url} ${request.failure()?.errorText || ''}` })
  })
  page.on('response', (response) => {
    if (response.status() < 400) return
    if (isIgnoredUrl(response.url(), ctx.args.config)) return
    const url = redactUrl(response.url())
    push({ signature: `http_${response.status()} ${response.request().method()} ${url}`, network: `${response.status()} ${response.request().method()} ${url}` })
  })
}

async function takeScreenshot(page, ctx, label) {
  try {
    mkdirSync(ctx.screenshotDir, { recursive: true })
    const name = `${label}-${ctx.args.runId}.png`.replace(/[^a-zA-Z0-9._-]+/g, '-')
    const target = join(ctx.screenshotDir, name)
    await page.screenshot({ path: target, fullPage: false, timeout: 10_000 })
    return target
  } catch {
    return ''
  }
}

async function collectToasts(page, selectors) {
  const joined = selectors && selectors.length ? selectors.join(',') : DEFAULT_ERROR_SELECTORS.join(',')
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
    if (text.length < minimum) findings.push({ signature: `blank_page body_chars=${text.length}` })
  } catch {
    findings.push({ signature: 'blank_page body_unreadable' })
  }
  for (const selector of config.crawl?.error_page_selectors || []) {
    try {
      if (await page.locator(selector).first().isVisible({ timeout: 500 })) {
        findings.push({ signature: `error_page selector=${selector}` })
      }
    } catch {
      // Not present is the normal case.
    }
  }
  return findings
}

async function discoverControls(page) {
  // The index is the control's position among ALL selector matches, because the
  // click below uses page.locator(CONTROL_SELECTOR).nth(index). Indexing the
  // filtered/visible subset instead would drift and click the wrong element.
  return page.$$eval(CONTROL_SELECTOR, (nodes) =>
    nodes
      .map((node, index) => ({ node, index }))
      .filter(({ node }) => node.getClientRects().length > 0)
      .slice(0, 250)
      .map(({ node, index }) => {
        const tag = node.tagName.toLowerCase()
        const role = (node.getAttribute('role') || (tag === 'a' ? 'a' : tag)).toLowerCase()
        const label = (node.getAttribute('aria-label') || node.innerText || node.value || '').replace(/\s+/g, ' ').trim().slice(0, 120)
        return { index, tag, role, label, href: node.getAttribute('href') || '', action: 'click' }
      }),
  )
}

function controlKey(control) {
  return `${control.tag}|${control.role}|${control.label}|${control.href}`
}

async function flushStep(page, ctx, { route, action, selector, kind, screenshotLabel }) {
  const toasts = await collectToasts(page, ctx.args.config?.crawl?.error_selectors)
  for (const toast of toasts) {
    ctx.pending.push({ signature: `error_toast: ${toast}`, console: toast })
  }
  const screenshot = kind === 'error' ? await takeScreenshot(page, ctx, screenshotLabel || slug(route)) : ''
  const pending = ctx.pending.splice(0)
  if (pending.length === 0) {
    ctx.emit(buildRecord(ctx, { kind: kind || 'ok', route, action, selector, signature: '', screenshot }))
    return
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
        networkExcerpt: event.network || '',
      }),
    )
  }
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

async function crawlRoute(page, ctx, config, route) {
  const base = ctx.args.baseUrl || config.target.base_url
  const routeUrl = new URL(route.path, base).toString()
  const maxActions = ctx.args.maxActions ?? Number(config.crawl?.max_actions_per_route ?? 8)
  const settle = Number(config.crawl?.settle_ms ?? 750)

  ctx.pending.splice(0)
  await page.goto(routeUrl, { waitUntil: 'domcontentloaded' })
  await page.waitForTimeout(settle)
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
      }),
    )
  }

  const allowed = plan.click.slice(0, maxActions)
  for (const planned of allowed) {
    await page.goto(routeUrl, { waitUntil: 'domcontentloaded' })
    await page.waitForTimeout(settle)
    const fresh = await discoverControls(page)
    const match = fresh.find((control) => controlKey(control) === controlKey(planned))
    if (!match) {
      ctx.emit(
        buildRecord(ctx, {
          kind: 'skipped',
          route: route.path,
          action: 'skipped',
          selector: planned.label || planned.href || `index=${planned.index}`,
          signature: 'skipped: control_not_found_on_reload',
        }),
      )
      continue
    }
    ctx.pending.splice(0)
    const selector = planned.label || planned.href || `index=${planned.index}`
    try {
      await page.locator(CONTROL_SELECTOR).nth(match.index).click({ timeout: Number(config.crawl?.action_timeout_ms ?? 5_000) })
      await page.waitForTimeout(settle)
    } catch (error) {
      ctx.pending.push({ signature: `click_failed: ${error.message}` })
    }
    for (const finding of await detectBlankOrErrorPage(page, config)) ctx.pending.push(finding)
    await flushStep(page, ctx, { route: route.path, action: 'click', selector, kind: 'ok', screenshotLabel: `${slug(route.path)}-${slug(selector)}` })
  }
}

/** Crawl one config and return the process exit code. */
export async function main(argv = process.argv.slice(2)) {
  const args = parseArgs(argv)
  const config = loadConfig(resolve(REPO_ROOT, args.config))
  if (args.listRoutes) {
    process.stdout.write(`${config.routes.map((route) => route.path).join('\n')}\n`)
    return 0
  }
  if (!args.out) throw new Error('--out <raw.jsonl> is required')

  const outPath = resolve(args.out)
  const screenshotDir = resolve(args.screenshots || join(dirname(outPath), 'screenshots'))
  mkdirSync(dirname(outPath), { recursive: true })
  writeEmpty(outPath)
  const ctx = makeContext(args, outPath, screenshotDir)
  ctx.args.config = config

  if (!process.env.EXPLORER_EMAIL || !process.env.EXPLORER_PASSWORD) {
    throw new Error('EXPLORER_EMAIL and EXPLORER_PASSWORD must be set; the read-only account is required to crawl')
  }

  const { chromium } = loadPlaywright()
  const base = args.baseUrl || config.target.base_url
  const browser = await chromium.launch({ headless: true })
  try {
    const context = await browser.newContext({ baseURL: base, viewport: { width: 1280, height: 900 } })
    const page = await context.newPage()
    attachCapture(page, ctx)
    try {
      await login(page, config, args)
    } catch (error) {
      ctx.emit(
        buildRecord(ctx, {
          kind: 'error',
          route: config.login?.path || '/login',
          action: 'navigate',
          selector: config.login?.submit_selector || 'login-submit',
          signature: `login_failed: ${error.message.split('\n')[0]}`,
          screenshot: await takeScreenshot(page, ctx, 'login-failed'),
        }),
      )
      return 2
    }
    ctx.pending.splice(0)
    for (const route of config.routes) {
      await crawlRoute(page, ctx, config, route)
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
  main()
    .then((code) => process.exit(code))
    .catch((error) => {
      process.stderr.write(`nightly-explorer driver failed: ${error.stack || error.message}\n`)
      process.exit(2)
    })
}
