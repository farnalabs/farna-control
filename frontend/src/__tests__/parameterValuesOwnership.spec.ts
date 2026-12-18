/**
 * Guard test: the shared parameter-value helper names both consuming views and
 * what each one uses the accessors for.
 *
 * `ParameterSchemasView.vue` uses the accessors for defaults, sets and
 * validation values; `PipelineEditorView.vue` uses them for node parameter
 * overrides. The module header is the documented ownership claim, so pin it
 * against the real imports too - a stale claim would misdirect an editor into
 * treating the helper as single-owner.
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

const VIEWS_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '../views')

function readViewSource(name: string): string {
  return readFileSync(resolve(VIEWS_DIR, name), 'utf8')
}

function helperHeader(source: string): string {
  const end = source.indexOf('*/')
  return end === -1 ? source : source.slice(0, end + 2)
}

describe('parameterValues helper ownership', () => {
  const header = helperHeader(readViewSource('parameterValues.ts'))

  it('documents both consuming views and their accessor uses', () => {
    expect(header).toContain('ParameterSchemasView.vue')
    expect(header).toContain('PipelineEditorView.vue')
    expect(header).toContain('defaults, sets and validation values')
    expect(header).toContain('node parameter overrides')
  })

  it('matches the views that actually import the helper', () => {
    expect(readViewSource('ParameterSchemasView.vue')).toContain("from './parameterValues'")
    expect(readViewSource('PipelineEditorView.vue')).toContain("from './parameterValues'")
  })
})
