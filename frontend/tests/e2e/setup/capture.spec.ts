import fs from 'node:fs'
import path from 'node:path'
import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import {
  CAPTURE_DATA_SOURCE,
  CAPTURE_FROZEN_TIME,
  CAPTURE_MANIFEST_NAME,
  CAPTURE_SCHEMA_VERSION,
  CAPTURE_SCROLLBARS,
  CAPTURE_SUITE_NAME,
  CAPTURE_VIEWPORT,
  assertCaptureFilename,
  captureScreen,
  prepareCapturePage,
  recordCapture,
  resolveCaptureDir,
  resolveGitSha,
  useCapturePage,
} from './capture'

const captureTest = test.extend<{ page: Page }>({
  page: async ({ baseURL }, use) => {
    await useCapturePage({ baseURL }, use)
  },
})

captureTest.describe('E2E screenshot capture helper', { tag: '@capture' }, () => {
  captureTest('resolves the capture output beneath frontend test-results', () => {
    const defaultDir = resolveCaptureDir()
    expect(path.isAbsolute(defaultDir)).toBe(true)
    expect(path.basename(defaultDir)).toBe('e2e-captures')
    expect(path.basename(path.dirname(defaultDir))).toBe('test-results')

    const relativeOverride = resolveCaptureDir('custom/captures')
    expect(path.isAbsolute(relativeOverride)).toBe(true)
    expect(relativeOverride.endsWith(path.join('custom', 'captures'))).toBe(true)

    const absoluteOverride = path.join(defaultDir, 'absolute-override')
    expect(resolveCaptureDir(absoluteOverride)).toBe(absoluteOverride)
  })

  captureTest('reads the public GITHUB_SHA environment variable for manifest provenance', ({}, testInfo) => {
    expect(resolveGitSha({ GITHUB_SHA: '  abc123def456  ' })).toBe('abc123def456')
    expect(resolveGitSha({})).toBe('unknown')

    const previous = process.env.GITHUB_SHA
    process.env.GITHUB_SHA = '0123456789abcdef0123456789abcdef01234567'
    try {
      const outputDir = testInfo.outputPath('env-sha-out')
      const manifest = recordCapture('env-sha.png', {
        outputDir,
        generatedAt: new Date('2026-06-01T00:00:00.000Z'),
      })
      expect(manifest.git_sha).toBe('0123456789abcdef0123456789abcdef01234567')
      const written = JSON.parse(
        fs.readFileSync(path.join(outputDir, CAPTURE_MANIFEST_NAME), 'utf-8'),
      ) as { git_sha: string }
      expect(written.git_sha).toBe('0123456789abcdef0123456789abcdef01234567')
    } finally {
      if (previous === undefined) delete process.env.GITHUB_SHA
      else process.env.GITHUB_SHA = previous
    }
  })

  captureTest('writes the screenshot and safe manifest metadata', async ({ page }, testInfo) => {
    await page.setContent('<!doctype html><html><body><main><h1>Capture fixture</h1></main></body></html>')
    const outputDir = testInfo.outputPath('capture-out')

    const capture = await captureScreen(page, 'onboarding-initial.png', {
      outputDir,
      gitSha: 'sha-from-test',
      generatedAt: new Date('2026-06-01T00:00:00.000Z'),
    })

    expect(capture.path).toBe(path.join(outputDir, 'onboarding-initial.png'))
    expect(fs.existsSync(capture.path)).toBe(true)
    expect(fs.readFileSync(capture.path).subarray(0, 8).toString('hex')).toBe('89504e470d0a1a0a')

    const manifestPath = path.join(outputDir, CAPTURE_MANIFEST_NAME)
    expect(fs.existsSync(manifestPath)).toBe(true)
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8')) as Record<string, unknown>
    expect(manifest).toEqual({
      schema_version: CAPTURE_SCHEMA_VERSION,
      suite: CAPTURE_SUITE_NAME,
      git_sha: 'sha-from-test',
      generated_at: '2026-06-01T00:00:00.000Z',
      viewport: { width: CAPTURE_VIEWPORT.width, height: CAPTURE_VIEWPORT.height },
      color_scheme: 'dark',
      data_source: CAPTURE_DATA_SOURCE,
      scrollbars: CAPTURE_SCROLLBARS,
      captures: ['onboarding-initial.png'],
    })
    expect(CAPTURE_DATA_SOURCE).toBe('local mocked fixtures')
    expect(CAPTURE_SCROLLBARS).toBe('visible')
    expect(page.viewportSize()).toEqual({ width: 1440, height: 900 })
    expect(fs.existsSync(path.join(outputDir, '.manifest.lock'))).toBe(false)
    expect(fs.readdirSync(outputDir).filter((name) => name.endsWith('.tmp'))).toHaveLength(0)
  })

  captureTest('merges manifest captures independently of test ordering', ({}, testInfo) => {
    const outputDir = testInfo.outputPath('order-out')
    recordCapture('pipeline-list.png', {
      outputDir,
      gitSha: 'sha-order',
      generatedAt: new Date('2026-06-01T00:00:01.000Z'),
    })
    recordCapture('onboarding-success.png', {
      outputDir,
      gitSha: 'sha-order',
      generatedAt: new Date('2026-06-01T00:00:02.000Z'),
    })
    recordCapture('pipeline-list.png', {
      outputDir,
      gitSha: 'sha-order',
      generatedAt: new Date('2026-06-01T00:00:03.000Z'),
    })

    const manifestPath = path.join(outputDir, CAPTURE_MANIFEST_NAME)
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8')) as {
      generated_at: string
      captures: string[]
    }
    expect(manifest.captures).toEqual(['onboarding-success.png', 'pipeline-list.png'])
    expect(manifest.generated_at).toBe('2026-06-01T00:00:03.000Z')
  })

  captureTest('rejects capture names outside the stable lowercase png contract', async ({ page }, testInfo) => {
    expect(() => assertCaptureFilename('onboarding-initial.png')).not.toThrow()
    expect(() => assertCaptureFilename('../escape.png')).toThrow(/invalid capture filename/)
    expect(() => assertCaptureFilename('Onboarding Initial.png')).toThrow(/invalid capture filename/)

    const outputDir = testInfo.outputPath('invalid-out')
    await expect(captureScreen(page, '../escape.png', { outputDir })).rejects.toThrow(
      /invalid capture filename/,
    )
    expect(fs.existsSync(outputDir)).toBe(false)
  })

  captureTest('fails loudly on invalid manifest state and timestamps', ({}, testInfo) => {
    const outputDir = testInfo.outputPath('invalid-state')
    fs.mkdirSync(outputDir, { recursive: true })
    const manifestPath = path.join(outputDir, CAPTURE_MANIFEST_NAME)

    fs.writeFileSync(manifestPath, '{not json')
    expect(() => recordCapture('valid-name.png', { outputDir })).toThrow(/failed to parse existing manifest/)

    fs.writeFileSync(manifestPath, JSON.stringify({ captures: [1] }))
    expect(() => recordCapture('valid-name.png', { outputDir })).toThrow(/string "captures" list/)

    fs.rmSync(manifestPath)
    expect(() => recordCapture('valid-name.png', { outputDir, generatedAt: 'not-a-date' })).toThrow(
      /invalid generatedAt timestamp/,
    )
    expect(() => recordCapture('valid-name.png', { outputDir, generatedAt: new Date('invalid') })).toThrow(
      /invalid generatedAt Date/,
    )
  })

  captureTest('renders a native scrollbar on an overflowing container', async ({ page }) => {
    // Mirrors the app's own scrollbar rules (frontend/src/style.css): the
    // ::-webkit-scrollbar declaration makes the scrollbar consume layout width
    // on every OS, including macOS overlay scrollbars. With Chromium's default
    // --hide-scrollbars launch the width is 0.
    await page.setContent(`<!doctype html>
      <html><head><style>
        body { margin: 0; }
        ::-webkit-scrollbar { width: 10px; height: 10px; }
        #capture-scroller { width: 300px; height: 200px; overflow: scroll; }
      </style></head><body>
        <div id="capture-scroller"><div style="height: 800px">tall content</div></div>
      </body></html>`)

    const scrollbarWidth = await page.locator('#capture-scroller').evaluate(
      (el) => (el as HTMLElement).offsetWidth - (el as HTMLElement).clientWidth,
    )

    expect(scrollbarWidth).toBeGreaterThan(0)
  })

  captureTest('prepares the fixed viewport, dark scheme and frozen page clock', async ({ page }) => {
    await page.route('http://capture.test/**', (route) => {
      route.fulfill({
        status: 200,
        contentType: 'text/html',
        body: '<!doctype html><html class="light"><body><main>Prepared capture</main></body></html>',
      })
    })
    await prepareCapturePage(page)
    await page.goto('http://capture.test/')
    expect(page.viewportSize()).toEqual(CAPTURE_VIEWPORT)
    expect(await page.evaluate(() => window.matchMedia('(prefers-color-scheme: dark)').matches)).toBe(true)
    expect(await page.evaluate(() => window.matchMedia('(prefers-reduced-motion: reduce)').matches)).toBe(true)
    expect(await page.evaluate(() => Date.now())).toBe(new Date(CAPTURE_FROZEN_TIME).getTime())
    expect(await page.evaluate(() => localStorage.getItem('assistant-panel-state'))).toBe('closed')
  })
})
