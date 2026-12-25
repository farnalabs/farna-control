import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { mount } from '@vue/test-utils'
import messages from '../locales/en-US.js'
import RunErrorTag from '../components/shared/RunErrorTag.vue'
import { errorCodeDescription } from '../utils/runUtils'

const REPO_ROOT = resolve(__dirname, '../../../')
const ERROR_CODES_PATH = resolve(REPO_ROOT, 'backend', 'src', 'farna', 'core', 'pipeline_engine', 'error_codes.py')

const CONSTANT_PATTERN = /^([A-Z_][A-Z0-9_]*)\s*(?::\s*string\s*)?=\s*"([^"]+)"/gm
const REGISTRY_KEY_PATTERN = /^\s*(?:"([^"]+)"|([A-Z_][A-Z0-9_]*))\s*:\s*ErrorCodeSpec\(/
const ALIAS_ENTRY_PATTERN = /^\s*"([^"]+)"\s*:\s*(?:"([^"]+)"|([A-Z_][A-Z0-9_]*))/
const REGISTRY_START_PATTERN = /^ERROR_CODE_REGISTRY\b.*=\s*\{/m
const ALIASES_START_PATTERN = /^LEGACY_ALIASES\b.*=\s*\{/m

interface RegistrySnapshot {
  registryKeys: string[]
  aliasKeys: string[]
  aliasTargets: string[]
}

function isCommentLine(line: string): boolean {
  return /^\s*#/.test(line)
}

function parseRegistry(): RegistrySnapshot {
  const source = readFileSync(ERROR_CODES_PATH, 'utf-8')
  const constants = new Map<string, string>()
  for (const match of source.matchAll(CONSTANT_PATTERN)) {
    constants.set(match[1], match[2])
  }

  const registryStart = source.search(REGISTRY_START_PATTERN)
  if (registryStart < 0) throw new Error('ERROR_CODE_REGISTRY declaration not found')
  const aliasStart = source.slice(registryStart).search(ALIASES_START_PATTERN)
  if (aliasStart < 0) throw new Error('LEGACY_ALIASES declaration not found after ERROR_CODE_REGISTRY')
  const registryBlock = source.slice(registryStart, registryStart + aliasStart)
  const aliasesBlock = source.slice(registryStart + aliasStart)

  const registryLines = registryBlock.split('\n').filter((line) => !isCommentLine(line))
  const registryKeys: string[] = []
  for (const line of registryLines) {
    const match = line.match(REGISTRY_KEY_PATTERN)
    if (!match) continue
    const key = match[1] ?? constants.get(match[2])
    if (!key) throw new Error(`Unresolved registry key constant: ${line.trim()}`)
    registryKeys.push(key)
  }
  const specSites = registryLines.join('\n').match(/ErrorCodeSpec\(/g) ?? []
  if (registryKeys.length !== specSites.length) {
    throw new Error(`Parsed ${registryKeys.length} registry keys but found ${specSites.length} ErrorCodeSpec entries`)
  }

  const aliasHeaderEnd = aliasesBlock.indexOf('\n')
  if (aliasHeaderEnd < 0) throw new Error('LEGACY_ALIASES header is malformed')
  const aliasBlockEnd = aliasesBlock.indexOf('\n}', aliasHeaderEnd)
  if (aliasBlockEnd < 0) throw new Error('LEGACY_ALIASES closing brace not found')
  const aliasLines = aliasesBlock
    .slice(aliasHeaderEnd + 1, aliasBlockEnd)
    .split('\n')
    .filter((line) => !isCommentLine(line))
  const aliasKeys: string[] = []
  const aliasTargets: string[] = []
  for (const line of aliasLines) {
    const trimmed = line.trim()
    if (!trimmed) continue
    const match = line.match(ALIAS_ENTRY_PATTERN)
    if (!match) throw new Error(`Unparsed LEGACY_ALIASES line: ${trimmed}`)
    const target = match[2] ?? constants.get(match[3])
    if (!target) throw new Error(`Unresolved alias target constant: ${trimmed}`)
    aliasKeys.push(match[1])
    aliasTargets.push(target)
  }

  return { registryKeys, aliasKeys, aliasTargets }
}

function flattenMessages(value: unknown, prefix = '', out = new Map<string, string>()): Map<string, string> {
  if (typeof value !== 'object' || value === null) return out
  for (const [key, nested] of Object.entries(value as Record<string, unknown>)) {
    const next = prefix ? `${prefix}.${key}` : key
    if (typeof nested === 'string') {
      out.set(next, nested)
    } else {
      flattenMessages(nested, next, out)
    }
  }
  return out
}

const enUS = messages as Record<string, unknown>
const flatMessages = flattenMessages(enUS)
const registry = parseRegistry()
const descriptionPrefix = 'errorCodeDescriptions.'
const descriptionKeys = [...flatMessages.keys()]
  .filter((key) => key.startsWith(descriptionPrefix))
  .map((key) => key.slice(descriptionPrefix.length))
const descriptionFor = (code: string): string | undefined => flatMessages.get(`${descriptionPrefix}${code}`)
const labelFor = (code: string): string => flatMessages.get(`errorCodes.${code}`) ?? 'Unknown error'

describe('errorCodeDescriptions coverage (FAR-1619)', () => {
  it('parses the backend error-code registry and aliases', () => {
    expect(registry.registryKeys.length).toBeGreaterThan(0)
    expect(new Set(registry.registryKeys).size).toBe(registry.registryKeys.length)
    expect(registry.aliasKeys.length).toBeGreaterThan(0)
  })

  it('gives every registry code a real description instead of its short label', () => {
    for (const code of registry.registryKeys) {
      const description = descriptionFor(code)
      expect(description, `missing description for ${code}`).toBeDefined()
      expect(description?.length, `description too short for ${code}`).toBeGreaterThan(30)
      expect(description, `description repeats label for ${code}`).not.toBe(labelFor(code))
    }
  })

  it('gives every description a remediation or system-action cue', () => {
    const actionCue =
      /re-?run|check|configure|update|top up|reduce|raise|enable|disable|bind|remove|assign|fix|wait|address|review|destroy|confirm|re-trigger|contact|no action|switch|start a (new|fresh)|use (a|an|the)|verify|correct|restore|turn .* off|trigger|rebuild|re-create/i
    for (const code of registry.registryKeys) {
      expect(actionCue.test(descriptionFor(code) ?? ''), `description for ${code} has no action cue`).toBe(true)
    }
  })

  it('has no description entries outside the registry', () => {
    for (const key of descriptionKeys) {
      expect(registry.registryKeys, `stale description key ${key}`).toContain(key)
    }
  })

  it('covers legacy aliases through their canonical registry codes only', () => {
    for (const target of registry.aliasTargets) {
      expect(registry.registryKeys, `alias target ${target} is not a registry key`).toContain(target)
      expect(descriptionFor(target), `missing description for alias target ${target}`).toBeDefined()
    }
    for (const alias of registry.aliasKeys) {
      expect(descriptionKeys, `alias ${alias} must not have a separate description`).not.toContain(alias)
    }
  })

  it('resolves every registry code description through the locale helper', () => {
    const t = (key: string): string => flatMessages.get(key) ?? key
    for (const code of registry.registryKeys) {
      const resolved = errorCodeDescription(code, t)
      expect(resolved, `helper did not resolve ${code}`).toBe(descriptionFor(code))
      expect(resolved, `helper fell back to label for ${code}`).not.toBe(labelFor(code))
    }
  })

  it('shows each registry code description as the pill hover tooltip', () => {
    for (const code of registry.registryKeys) {
      const wrapper = mount(RunErrorTag, { props: { code } })
      const title = wrapper.attributes('title')
      expect(title, `tooltip for ${code}`).toBe(descriptionFor(code))
      expect(title, `tooltip fell back to label for ${code}`).not.toBe(labelFor(code))
      wrapper.unmount()
    }
  })
})
