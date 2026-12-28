import { existsSync, mkdirSync, writeFileSync } from 'node:fs'
import type { Profiler } from 'node:inspector'
import { join, resolve } from 'node:path'
import type { CDPSession, Page } from '@playwright/test'

const FRONTEND_DIR = resolve(__dirname, '../../..')
const COVERAGE_DIR = resolve(__dirname, '../../../.coverage/e2e')

// A V8 script coverage entry, already mapped back to a source file path.
export interface E2ECoverageEntry {
  path: string
  functions: Profiler.FunctionCoverage[]
}

// The CDP session must outlive startCoverage() and be reachable from
// stopCoverage(), so it is keyed by the page it belongs to rather than being
// attached as ad-hoc state on Playwright's own Page object.
const cdpSessions = new WeakMap<Page, CDPSession>()

function viteUrlToPath(url: string): string {
  try {
    const pathname = new URL(url).pathname.replace(/^\//, '')
    return join(FRONTEND_DIR, pathname)
  } catch {
    return url
  }
}

export async function startCoverage(page: Page): Promise<void> {
  try {
    const cdp = await page.context().newCDPSession(page)
    await cdp.send('Profiler.enable')
    await cdp.send('Profiler.startPreciseCoverage', { callCount: true, detailed: true })
    cdpSessions.set(page, cdp)
  } catch (e) {
    console.warn('[e2e-coverage] failed to start CDP coverage session', e)
  }
}

export async function stopCoverage(page: Page): Promise<void> {
  try {
    const cdp = cdpSessions.get(page)
    if (!cdp) return
    const result = await cdp.send('Profiler.takePreciseCoverage')
    await cdp.send('Profiler.stopPreciseCoverage')
    await cdp.detach()

    const coverageData: E2ECoverageEntry[] = []
    for (const entry of result.result) {
      if (!entry.url.includes('/src/') || entry.url.includes('node_modules')) continue
      coverageData.push({
        path: viteUrlToPath(entry.url),
        functions: entry.functions.map((f) => ({
          functionName: f.functionName,
          ranges: (f.ranges || []).map((r) => ({ startOffset: r.startOffset, endOffset: r.endOffset, count: r.count ?? 0 })),
          isBlockCoverage: f.isBlockCoverage,
        })),
      })
    }

    const suffixArr = new Uint8Array(8)
    crypto.getRandomValues(suffixArr)
    const suffix = Array.from(suffixArr, (b) => b.toString(16).padStart(2, '0')).join('')
    const coverageFile = join(COVERAGE_DIR, `coverage-${Date.now()}-${suffix}.json`)
    if (!existsSync(COVERAGE_DIR)) mkdirSync(COVERAGE_DIR, { recursive: true })
    writeFileSync(coverageFile, JSON.stringify(coverageData))
  } catch (e) {
    console.warn('[e2e-coverage] failed to persist coverage data', e)
  }
}
