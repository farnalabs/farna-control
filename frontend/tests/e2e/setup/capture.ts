import fs from 'node:fs'
import path from 'node:path'
import { chromium } from '@playwright/test'
import type { LaunchOptions, Page } from '@playwright/test'
import { startCoverage, stopCoverage } from './coverage'

export const CAPTURE_SCHEMA_VERSION = 1
export const CAPTURE_SUITE_NAME = 'first-run-e2e-captures'
export const CAPTURE_MANIFEST_NAME = 'manifest.json'
export const CAPTURE_VIEWPORT = { width: 1440, height: 900 } as const
export const CAPTURE_COLOR_SCHEME = 'dark' as const
export const CAPTURE_DATA_SOURCE = 'local mocked fixtures' as const
export const CAPTURE_FROZEN_TIME = '2026-01-15T12:00:00.000Z'

/**
 * FAR-3576: Playwright launches Chromium with `--hide-scrollbars`, so a
 * screenshot taken on the default launch renders no native scrollbars while
 * the real app does (`frontend/src/style.css` defines the custom scrollbar).
 * Capture tests opt out of that default through the capture page fixture;
 * regression and smoke tests keep the default launch.
 */
export const CAPTURE_LAUNCH_OPTIONS: LaunchOptions = {
  ignoreDefaultArgs: ['--hide-scrollbars'],
}

function scrollbarsStateFor(launchOptions: LaunchOptions): 'visible' | 'hidden' {
  const ignored = launchOptions.ignoreDefaultArgs
  if (ignored === true) return 'visible'
  const hidesScrollbars = Array.isArray(ignored) && ignored.includes('--hide-scrollbars')
  return hidesScrollbars ? 'visible' : 'hidden'
}

export const CAPTURE_SCROLLBARS = scrollbarsStateFor(CAPTURE_LAUNCH_OPTIONS)

export interface CapturePageOptions {
  baseURL?: string
}

/**
 * Run a capture test body against a page from a Chromium launched with
 * CAPTURE_LAUNCH_OPTIONS. Playwright rejects `test.use({ launchOptions })`
 * inside a `test.describe` group ("Cannot use({ launchOptions }) in a describe
 * group, because it forces a new worker"), and the onboarding and first-run
 * golden-path spec files also hold `@regression` tests that must keep the
 * default launch, so the capture tests request this test-scoped page fixture
 * instead. Coverage collection is preserved; Playwright's automatic failure
 * trace and screenshot do not attach to this separate browser.
 */
export async function capturePageFixture(
  { baseURL }: CapturePageOptions,
  use: (page: Page) => Promise<void>,
): Promise<void> {
  const browser = await chromium.launch(CAPTURE_LAUNCH_OPTIONS)
  try {
    const context = await browser.newContext({ baseURL })
    const page = await context.newPage()
    const coverageEnabled = process.env.VITE_COVERAGE === 'true'
    if (coverageEnabled) await startCoverage(page)
    await use(page)
    if (coverageEnabled) await stopCoverage(page)
  } finally {
    await browser.close()
  }
}

const FRONTEND_ROOT = path.resolve(__dirname, '..', '..', '..')
const MANIFEST_LOCK_NAME = '.manifest.lock'
const MANIFEST_LOCK_TIMEOUT_MS = 5_000
const MANIFEST_LOCK_RETRY_MS = 10

export interface CaptureManifest {
  schema_version: number
  suite: string
  git_sha: string
  generated_at: string
  viewport: { width: number; height: number }
  color_scheme: string
  data_source: string
  scrollbars: string
  captures: string[]
}

export interface CaptureRecordOptions {
  outputDir?: string
  gitSha?: string
  generatedAt?: Date | string
}

export interface CaptureScreenOptions extends CaptureRecordOptions {
  fullPage?: boolean
}

export interface CaptureScreenResult {
  filename: string
  path: string
  manifest: CaptureManifest
}

function sleepSync(ms: number): void {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

function withManifestLock<T>(outputDir: string, callback: () => T): T {
  const lockPath = path.join(outputDir, MANIFEST_LOCK_NAME)
  const deadline = Date.now() + MANIFEST_LOCK_TIMEOUT_MS
  let lockFd: number | null = null
  while (lockFd === null) {
    try {
      lockFd = fs.openSync(lockPath, 'wx')
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
      if (Date.now() >= deadline) {
        throw new Error(`[e2e-capture] timed out waiting for manifest lock at ${lockPath}`)
      }
      sleepSync(MANIFEST_LOCK_RETRY_MS)
    }
  }
  try {
    return callback()
  } finally {
    fs.closeSync(lockFd)
    fs.rmSync(lockPath, { force: true })
  }
}

function writeManifestAtomic(manifestPath: string, manifest: CaptureManifest): void {
  const tmpPath = `${manifestPath}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`
  try {
    fs.writeFileSync(tmpPath, `${JSON.stringify(manifest, null, 2)}\n`)
    fs.renameSync(tmpPath, manifestPath)
  } catch (error) {
    fs.rmSync(tmpPath, { force: true })
    throw error
  }
}

export function resolveCaptureDir(override?: string): string {
  const configured = (override ?? '').trim()
  if (!configured) return path.join(FRONTEND_ROOT, 'test-results', 'e2e-captures')
  return path.isAbsolute(configured) ? configured : path.resolve(FRONTEND_ROOT, configured)
}

export function resolveGitSha(env: NodeJS.ProcessEnv = process.env): string {
  const sha = (env.GITHUB_SHA ?? '').trim()
  return sha || 'unknown'
}

export function assertCaptureFilename(filename: string): string {
  if (!/^[a-z0-9][a-z0-9-]*\.png$/.test(filename)) {
    throw new Error(
      `[e2e-capture] invalid capture filename "${filename}"; expected a lowercase .png name such as "onboarding-initial.png"`,
    )
  }
  return filename
}

function toIsoTimestamp(value: Date | string | undefined): string {
  if (value instanceof Date) {
    if (Number.isNaN(value.getTime())) {
      throw new Error('[e2e-capture] invalid generatedAt Date')
    }
    return value.toISOString()
  }
  if (typeof value === 'string') {
    const parsed = new Date(value)
    if (Number.isNaN(parsed.getTime())) {
      throw new Error(`[e2e-capture] invalid generatedAt timestamp "${value}"`)
    }
    return parsed.toISOString()
  }
  return new Date().toISOString()
}

function buildManifest(captures: string[], options: CaptureRecordOptions): CaptureManifest {
  return {
    schema_version: CAPTURE_SCHEMA_VERSION,
    suite: CAPTURE_SUITE_NAME,
    git_sha: options.gitSha ?? resolveGitSha(),
    generated_at: toIsoTimestamp(options.generatedAt),
    viewport: { width: CAPTURE_VIEWPORT.width, height: CAPTURE_VIEWPORT.height },
    color_scheme: CAPTURE_COLOR_SCHEME,
    data_source: CAPTURE_DATA_SOURCE,
    scrollbars: CAPTURE_SCROLLBARS,
    captures: [...captures].sort(),
  }
}

function readManifest(manifestPath: string): CaptureManifest | null {
  if (!fs.existsSync(manifestPath)) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'))
  } catch (error) {
    throw new Error(`[e2e-capture] failed to parse existing manifest at ${manifestPath}`, { cause: error })
  }
  const captures = (parsed as { captures?: unknown } | null)?.captures
  if (!Array.isArray(captures) || !captures.every((name) => typeof name === 'string')) {
    throw new Error(
      `[e2e-capture] existing manifest at ${manifestPath} does not carry a string "captures" list`,
    )
  }
  return parsed as CaptureManifest
}

export function recordCapture(filename: string, options: CaptureRecordOptions = {}): CaptureManifest {
  const safeName = assertCaptureFilename(filename)
  const outputDir = resolveCaptureDir(options.outputDir)
  fs.mkdirSync(outputDir, { recursive: true })
  return withManifestLock(outputDir, () => {
    const manifestPath = path.join(outputDir, CAPTURE_MANIFEST_NAME)
    const existing = readManifest(manifestPath)
    const captures = new Set<string>(existing?.captures ?? [])
    captures.add(safeName)
    const manifest = buildManifest([...captures], options)
    writeManifestAtomic(manifestPath, manifest)
    return manifest
  })
}

export async function prepareCapturePage(
  page: Page,
  frozenTime: string = CAPTURE_FROZEN_TIME,
): Promise<void> {
  await page.setViewportSize(CAPTURE_VIEWPORT)
  await page.emulateMedia({ colorScheme: CAPTURE_COLOR_SCHEME, reducedMotion: 'reduce' })
  await page.addInitScript(() => {
    localStorage.setItem('assistant-panel-state', 'closed')
  })
  await page.clock.setFixedTime(new Date(frozenTime))
}

export async function captureScreen(
  page: Page,
  filename: string,
  options: CaptureScreenOptions = {},
): Promise<CaptureScreenResult> {
  const safeName = assertCaptureFilename(filename)
  const outputDir = resolveCaptureDir(options.outputDir)

  await page.setViewportSize(CAPTURE_VIEWPORT)
  await page.emulateMedia({ colorScheme: CAPTURE_COLOR_SCHEME, reducedMotion: 'reduce' })
  fs.mkdirSync(outputDir, { recursive: true })
  const screenshotPath = path.join(outputDir, safeName)
  await page.screenshot({
    path: screenshotPath,
    fullPage: options.fullPage ?? false,
    animations: 'disabled',
    caret: 'hide',
  })
  const manifest = recordCapture(safeName, options)
  return { filename: safeName, path: screenshotPath, manifest }
}
