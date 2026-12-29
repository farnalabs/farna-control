import { defineStore } from 'pinia'
import { ref } from 'vue'
import type {
  PageContext,
  PageContextDirtyEntry,
  PageContextValue,
} from '@/types/assistant'

export const PAGE_CONTEXT_SCHEMA_VERSION = 1
export const MAX_SERIALIZED_BYTES = 16384
const MAX_ROUTE_LENGTH = 200
const MAX_PARAM_ENTRIES = 20
const MAX_PARAM_KEY_LENGTH = 64
const MAX_PARAM_VALUE_LENGTH = 256
const MAX_ENTITIES = 20
const MAX_ENTITY_LENGTH = 120
const MAX_ENTRIES_PER_KIND = 30
const MAX_FIELD_LENGTH = 120
const MAX_VALUE_LENGTH = 500
const TRUNCATION_MARKER = '…[truncated]'

const SENSITIVE_FIELD_PATTERN = /pass(?:word|wd|phrase)?|secret|token|api[_-]?key|credential|authorization|cookie|session|otp|one[_-]?time|mfa|private[_-]?key|bearer|card[_-]?number|cvv|cvc|ssn|iban/i
const SECRET_VALUE_PREFIXES = ['Bearer ', 'Basic ', 'sk-', 'ghp_', 'github_pat_', 'eyJ']
const MASKED_VALUE_MARKERS = ['\u2022\u2022\u2022', '\u25cf', '***']
const SENSITIVE_AUTOCOMPLETE_TOKENS = ['current-password', 'new-password', 'one-time-code', 'cc-number', 'cc-csc', 'cc-exp', 'cc-exp-month', 'cc-exp-year']
const SAFE_INPUT_TYPES = new Set(['text', 'search', 'url', 'email', 'number', 'tel'])

interface VisibleRegistration {
  field: string
  value: string
}

interface DraftRegistration {
  field: string
  value: string
  entity: string
  dirty: boolean
}

type DomCollectedDraft = DraftRegistration

interface BoundText {
  value: string
  truncated: boolean
}

function stripControlChars(value: string): string {
  return value.replace(/[\u0000-\u001F\u007F]/g, ' ')
}

function boundText(raw: string, max: number): BoundText {
  const clean = stripControlChars(raw).trim()
  if (clean.length <= max) {
    return { value: clean, truncated: false }
  }
  const keep = Math.max(0, max - TRUNCATION_MARKER.length)
  return { value: clean.slice(0, keep) + TRUNCATION_MARKER, truncated: true }
}

export function isSensitiveFieldName(name: string): boolean {
  return SENSITIVE_FIELD_PATTERN.test(name)
}

export function isSensitiveValue(value: string): boolean {
  if (MASKED_VALUE_MARKERS.some(marker => value.includes(marker))) {
    return true
  }
  return SECRET_VALUE_PREFIXES.some(prefix => value.startsWith(prefix))
}

export function isSensitivePageContextEntry(field: string, value: string): boolean {
  if (isSensitiveFieldName(field)) {
    return true
  }
  return isSensitiveValue(value)
}

function boundParams(params: Record<string, string>): { params: Record<string, string>; truncated: boolean } {
  const bounded: Record<string, string> = {}
  let truncated = false
  const entries = Object.entries(params)
  if (entries.length > MAX_PARAM_ENTRIES) {
    truncated = true
  }
  for (const [rawKey, rawValue] of entries.slice(0, MAX_PARAM_ENTRIES)) {
    const key = boundText(rawKey, MAX_PARAM_KEY_LENGTH)
    const value = boundText(rawValue, MAX_PARAM_VALUE_LENGTH)
    if (key.truncated) truncated = true
    if (value.truncated) truncated = true
    if (!key.value) {
      truncated = true
      continue
    }
    bounded[key.value] = value.value
  }
  return { params: bounded, truncated }
}

function boundEntities(entities: string[]): { entities: string[]; truncated: boolean } {
  const bounded: string[] = []
  let truncated = entities.length > MAX_ENTITIES
  for (const raw of entities.slice(0, MAX_ENTITIES)) {
    const entity = boundText(raw, MAX_ENTITY_LENGTH)
    if (entity.truncated) truncated = true
    if (!entity.value) {
      truncated = true
      continue
    }
    bounded.push(entity.value)
  }
  return { entities: bounded, truncated }
}

export function boundValueEntries(
  entries: Array<{ field: string; value: string }>,
  provenance: PageContextValue['provenance'],
): { entries: PageContextValue[]; truncated: boolean } {
  const seen = new Set<string>()
  const kept: PageContextValue[] = []
  let truncated = false
  for (const entry of entries) {
    const field = boundText(entry.field, MAX_FIELD_LENGTH)
    const value = boundText(entry.value, MAX_VALUE_LENGTH)
    if (field.truncated) truncated = true
    if (value.truncated) truncated = true
    if (!field.value) {
      truncated = true
      continue
    }
    if (isSensitivePageContextEntry(field.value, value.value)) {
      continue
    }
    if (seen.has(field.value)) {
      truncated = true
      continue
    }
    if (kept.length >= MAX_ENTRIES_PER_KIND) {
      truncated = true
      continue
    }
    seen.add(field.value)
    kept.push({ field: field.value, value: value.value, provenance })
  }
  return { entries: kept, truncated }
}

export function boundDirtyEntries(entries: PageContextDirtyEntry[]): { entries: PageContextDirtyEntry[]; truncated: boolean } {
  const seen = new Set<string>()
  const kept: PageContextDirtyEntry[] = []
  let truncated = false
  for (const entry of entries) {
    const entity = boundText(entry.entity, MAX_ENTITY_LENGTH)
    const field = boundText(entry.field, MAX_FIELD_LENGTH)
    const value = boundText(entry.value, MAX_VALUE_LENGTH)
    if (entity.truncated) truncated = true
    if (field.truncated) truncated = true
    if (value.truncated) truncated = true
    if (!entity.value) {
      truncated = true
      continue
    }
    if (!field.value) {
      truncated = true
      continue
    }
    if (isSensitivePageContextEntry(field.value, value.value)) {
      continue
    }
    const key = `${entity.value}\u0000${field.value}`
    if (seen.has(key)) {
      truncated = true
      continue
    }
    if (kept.length >= MAX_ENTRIES_PER_KIND) {
      truncated = true
      continue
    }
    seen.add(key)
    kept.push({ entity: entity.value, field: field.value, value: value.value })
  }
  return { entries: kept, truncated }
}

function fitSerializedSize(payload: PageContext): PageContext {
  const next: PageContext = {
    ...payload,
    dirty: [...payload.dirty],
    visible: [...payload.visible],
    typed: [...payload.typed],
  }
  const removals: Array<'dirty' | 'visible' | 'typed'> = [
    ...next.dirty.map(() => 'dirty' as const),
    ...next.visible.map(() => 'visible' as const),
    ...next.typed.map(() => 'typed' as const),
  ]
  for (const key of removals) {
    if (serializedByteLength(JSON.stringify(next)) <= MAX_SERIALIZED_BYTES) {
      break
    }
    if (key === 'dirty') {
      next.dirty = next.dirty.slice(0, -1)
    } else if (key === 'visible') {
      next.visible = next.visible.slice(0, -1)
    } else {
      next.typed = next.typed.slice(0, -1)
    }
    next.truncated = true
  }
  return next
}

function serializedByteLength(value: string): number {
  return new TextEncoder().encode(value).length
}

export function boundPageContextPayload(base: PageContext): PageContext {
  const route = boundText(base.route, MAX_ROUTE_LENGTH)
  const params = boundParams(base.params)
  const entities = boundEntities(base.entities)
  const visible = boundValueEntries(base.visible, 'browser_observed')
  const typed = boundValueEntries(base.typed, 'user_typed')
  const dirty = boundDirtyEntries(base.dirty)
  let truncated = base.truncated
  if (route.truncated) truncated = true
  if (params.truncated) truncated = true
  if (entities.truncated) truncated = true
  if (visible.truncated) truncated = true
  if (typed.truncated) truncated = true
  if (dirty.truncated) truncated = true
  const payload: PageContext = {
    schema_version: PAGE_CONTEXT_SCHEMA_VERSION,
    route: route.value,
    params: params.params,
    entities: entities.entities,
    visible: visible.entries,
    typed: typed.entries,
    dirty: dirty.entries,
    truncated,
  }
  return fitSerializedSize(payload)
}

function isExcludedElement(element: Element): boolean {
  return element.closest('[data-assistant-context="off"], [data-sensitive]') !== null
}

function readDomDraft(element: Element): DomCollectedDraft | null {
  if (isExcludedElement(element)) return null
  const rawField = element.getAttribute('data-assistant-field')
  if (!rawField) return null
  const field = rawField.trim()
  if (!field) return null
  const tag = element.tagName.toLowerCase()
  let rawValue = ''
  if (tag === 'input') {
    const input = element as HTMLInputElement
    if (!SAFE_INPUT_TYPES.has(input.type)) return null
    rawValue = input.value
  } else if (tag === 'textarea') {
    rawValue = (element as HTMLTextAreaElement).value
  } else if (tag === 'select') {
    rawValue = (element as HTMLSelectElement).value
  } else {
    return null
  }
  const descriptor = [
    field,
    element.getAttribute('name'),
    element.getAttribute('id'),
    element.getAttribute('aria-label'),
  ].join(' ')
  const autocomplete = (element.getAttribute('autocomplete') ?? '').toLowerCase()
  if (SENSITIVE_AUTOCOMPLETE_TOKENS.some(token => autocomplete.includes(token))) return null
  if (isSensitivePageContextEntry(descriptor, rawValue)) return null
  const rawEntity = element.getAttribute('data-assistant-entity')
  return {
    field,
    value: rawValue,
    entity: rawEntity ? rawEntity.trim() : '',
    dirty: element.getAttribute('data-assistant-dirty') === 'true',
  }
}

export function collectOptInDomState(root: ParentNode | null | undefined): {
  visible: Array<{ field: string; value: string }>
  drafts: DomCollectedDraft[]
} {
  if (!root) {
    return { visible: [], drafts: [] }
  }
  const visible: Array<{ field: string; value: string }> = []
  for (const element of Array.from(root.querySelectorAll('[data-assistant-context="visible"]'))) {
    if (isExcludedElement(element)) continue
    const rawField = element.getAttribute('data-assistant-field')
    if (!rawField) continue
    const field = rawField.trim()
    if (!field) continue
    const rawText = element.textContent
    if (!rawText) continue
    const value = rawText.trim()
    if (!value) continue
    visible.push({ field, value })
  }
  const drafts: DomCollectedDraft[] = []
  for (const element of Array.from(root.querySelectorAll('[data-assistant-context="draft"]'))) {
    const draft = readDomDraft(element)
    if (draft) drafts.push(draft)
  }
  return { visible, drafts }
}

function defaultEntityFor(base: PageContext): string {
  return base.entities[0] ?? ''
}

function mergeVisibleEntries(
  baseEntries: Array<{ field: string; value: string }>,
  registry: VisibleRegistration[],
  dom: Array<{ field: string; value: string }>,
): Array<{ field: string; value: string }> {
  const merged: Array<{ field: string; value: string }> = []
  const seen = new Set<string>()
  for (const entry of [...baseEntries, ...registry, ...dom]) {
    if (seen.has(entry.field)) continue
    seen.add(entry.field)
    merged.push({ field: entry.field, value: entry.value })
  }
  return merged
}

function mergeDraftEntries(
  base: PageContext,
  registry: DraftRegistration[],
  dom: DomCollectedDraft[],
): DraftRegistration[] {
  const defaultEntity = defaultEntityFor(base)
  const merged: DraftRegistration[] = []
  const seen = new Set<string>()
  const baseDrafts: DraftRegistration[] = base.typed.map(entry => ({
    field: entry.field,
    value: entry.value,
    entity: defaultEntity,
    dirty: false,
  }))
  for (const entry of [...baseDrafts, ...registry, ...dom]) {
    if (seen.has(entry.field)) continue
    seen.add(entry.field)
    merged.push(entry)
  }
  return merged
}

function buildDirtyEntries(drafts: DraftRegistration[], defaultEntity: string, lastSent: Record<string, string>): PageContextDirtyEntry[] {
  const dirty: PageContextDirtyEntry[] = []
  for (const draft of drafts) {
    const entity = draft.entity || defaultEntity
    if (!entity) continue
    const baseline = lastSent[draft.field]
    const changed = baseline === undefined || baseline !== draft.value
    if (!draft.dirty && !changed) continue
    dirty.push({ entity, field: draft.field, value: draft.value })
  }
  return dirty
}

export const useAssistantPageContextStore = defineStore('assistant-page-context', () => {
  const visibleRegistrations = ref<Record<string, VisibleRegistration>>({})
  const draftRegistrations = ref<Record<string, DraftRegistration>>({})
  const lastSent = ref<Record<string, string>>({})

  function setVisibleField(field: string, value: string | null): void {
    if (value === null) {
      const next = { ...visibleRegistrations.value }
      delete next[field]
      visibleRegistrations.value = next
      return
    }
    const trimmed = field.trim()
    if (!trimmed) return
    if (isSensitivePageContextEntry(trimmed, value)) return
    visibleRegistrations.value = { ...visibleRegistrations.value, [trimmed]: { field: trimmed, value } }
  }

  function setDraftField(field: string, value: string, options: { entity?: string; dirty?: boolean } = {}): void {
    const trimmed = field.trim()
    if (!trimmed) return
    if (isSensitivePageContextEntry(trimmed, value)) return
    const entity = options.entity?.trim() ?? ''
    draftRegistrations.value = {
      ...draftRegistrations.value,
      [trimmed]: { field: trimmed, value, entity, dirty: options.dirty === true },
    }
  }

  function clearDraftField(field: string): void {
    const trimmed = field.trim()
    if (!(trimmed in draftRegistrations.value)) return
    const next = { ...draftRegistrations.value }
    delete next[trimmed]
    draftRegistrations.value = next
  }

  function collect(base: PageContext, root?: ParentNode | null): PageContext {
    const dom = collectOptInDomState(root === undefined ? document : root)
    const defaultEntity = defaultEntityFor(base)
    const visible = mergeVisibleEntries(base.visible, Object.values(visibleRegistrations.value), dom.visible)
    const drafts = mergeDraftEntries(base, Object.values(draftRegistrations.value), dom.drafts)
    const dirtyFromDrafts = buildDirtyEntries(drafts, defaultEntity, lastSent.value)
    return boundPageContextPayload({
      ...base,
      schema_version: PAGE_CONTEXT_SCHEMA_VERSION,
      visible: visible.map(entry => ({
        field: entry.field,
        value: entry.value,
        provenance: 'browser_observed' as const,
      })),
      typed: drafts.map(draft => ({
        field: draft.field,
        value: draft.value,
        provenance: 'user_typed' as const,
      })),
      dirty: [...base.dirty, ...dirtyFromDrafts],
    })
  }

  function markSent(snapshot: PageContext): void {
    const next = { ...lastSent.value }
    for (const entry of snapshot.typed) {
      next[entry.field] = entry.value
    }
    lastSent.value = next
  }

  return {
    visibleRegistrations,
    draftRegistrations,
    lastSent,
    setVisibleField,
    setDraftField,
    clearDraftField,
    collect,
    markSent,
  }
})
