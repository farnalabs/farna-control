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

const CAMEL_BOUNDARY_PATTERN = /([a-z0-9])([A-Z])/g
const NON_ALNUM_PATTERN = /[^a-zA-Z0-9]+/g
const SENSITIVE_FIELD_PATTERNS = [
  /(?:^| )(?:pass|passwd|password|passphrase|passcode|pwd|pin)(?: |$)/,
  /secret|token|api key|apikey|access key|signing key/,
  /encryption key|credential|authorization|cookie|session/,
  /otp|one time|mfa|private key|bearer|card number/,
  /cvv|cvc|ssn|iban|oauth|jwt/,
]
const SECRET_VALUE_PATTERNS = [
  /(?:bearer\s|basic\s)/i,
  /(?:sk-(?:live_|test_)?|sk_(?:live|test)_)/i,
  /AKIA[0-9a-z]{8,}/i,
  /xox[bp]-/i,
  /gh[opsu]_|github_pat_|glpat-/i,
  /AIza|eyJ[a-z0-9_-]{8,}/i,
]
const MASKED_VALUE_PATTERN = /\u2022{2,}|\u25cf|\*{2,}/
const SECRET_QUERY_PATTERN = /(?:^|[?&;\s])(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)\s*=/i
const CONTROL_CHARS_PATTERN = /[\u0000-\u001F\u007F\u2028\u2029]/g
const SAFE_INPUT_TYPES = new Set(['text', 'search', 'url', 'email', 'number', 'tel', 'date', 'datetime-local', 'time', 'month', 'week'])
const SENSITIVE_AUTOCOMPLETE_TOKENS = new Set([
  'current-password',
  'new-password',
  'one-time-code',
  'cc-number',
  'cc-csc',
  'cc-exp',
  'cc-exp-month',
  'cc-exp-year',
  'cc-name',
])

interface VisibleRegistration {
  entity: string
  field: string
  value: string
}

interface DraftRegistration {
  entity: string
  field: string
  value: string
  dirty: boolean
}

interface DomVisibleEntry {
  entity: string
  field: string
  value: string
}

type DomCollectedDraft = DraftRegistration

interface BoundText {
  value: string
  truncated: boolean
}

interface BoundTextOptions {
  trim?: boolean
}

function entryKey(entity: string, field: string): string {
  return `${entity}\u0000${field}`
}

function normalizeFieldName(name: string): string {
  return name.replace(CAMEL_BOUNDARY_PATTERN, '$1 $2').replace(NON_ALNUM_PATTERN, ' ').trim().toLowerCase()
}

function stripControlChars(value: string): string {
  return value.replace(CONTROL_CHARS_PATTERN, ' ')
}

function boundText(raw: string, max: number, options: BoundTextOptions = {}): BoundText {
  const clean = stripControlChars(raw)
  const prepared = options.trim === false ? clean : clean.trim()
  if (prepared.length <= max) {
    return { value: prepared, truncated: false }
  }
  const keep = Math.max(0, max - TRUNCATION_MARKER.length)
  return { value: prepared.slice(0, keep) + TRUNCATION_MARKER, truncated: true }
}

export function isSensitiveFieldName(name: string): boolean {
  const normalized = normalizeFieldName(name)
  return SENSITIVE_FIELD_PATTERNS.some(pattern => pattern.test(normalized))
}

export function isSensitiveValue(value: string): boolean {
  return MASKED_VALUE_PATTERN.test(value) || SECRET_VALUE_PATTERNS.some(pattern => pattern.test(value)) || SECRET_QUERY_PATTERN.test(value)
}

export function isSensitivePageContextEntry(field: string, value: string): boolean {
  return isSensitiveFieldName(field) || isSensitiveValue(value)
}

function isSensitiveEntity(entity: string): boolean {
  return isSensitiveFieldName(entity) || isSensitiveValue(entity)
}

function boundParams(params: Record<string, string>): { params: Record<string, string>; truncated: boolean } {
  const bounded: Record<string, string> = {}
  let truncated = false
  const entries = Object.entries(params)
  if (entries.length > MAX_PARAM_ENTRIES) {
    truncated = true
  }
  for (const [rawKey, rawValue] of entries.slice(0, MAX_PARAM_ENTRIES)) {
    if (isSensitivePageContextEntry(rawKey, rawValue)) {
      continue
    }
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
    if (isSensitiveEntity(raw)) {
      continue
    }
    const entity = boundText(raw, MAX_ENTITY_LENGTH)
    if (entity.truncated) truncated = true
    if (!entity.value) {
      truncated = true
      continue
    }
    if (!bounded.includes(entity.value)) bounded.push(entity.value)
  }
  return { entities: bounded, truncated }
}

interface PreparedEntry {
  entity: BoundText
  field: BoundText
  value: BoundText
  truncated: boolean
  valid: boolean
}

function prepareEntry(
  rawEntity: string,
  rawField: string,
  rawValue: string,
  requireEntity: boolean,
): PreparedEntry | null {
  if (isSensitiveEntity(rawEntity) || isSensitivePageContextEntry(rawField, rawValue)) {
    return null
  }
  const entity = boundText(rawEntity, MAX_ENTITY_LENGTH)
  const field = boundText(rawField, MAX_FIELD_LENGTH)
  const value = boundText(rawValue, MAX_VALUE_LENGTH, { trim: false })
  const truncated = entity.truncated || field.truncated || value.truncated
  const valid = Boolean(field.value) && (!requireEntity || Boolean(entity.value))
  return { entity, field, value, truncated, valid }
}

export function boundValueEntries(
  entries: Array<{ entity?: string; field: string; value: string }>,
  provenance: PageContextValue['provenance'],
): { entries: PageContextValue[]; truncated: boolean } {
  const seen = new Set<string>()
  const kept: PageContextValue[] = []
  let truncated = false
  for (const entry of entries) {
    const prepared = prepareEntry(entry.entity ?? '', entry.field, entry.value, false)
    if (!prepared) continue
    if (prepared.truncated) truncated = true
    if (!prepared.valid) {
      truncated = true
      continue
    }
    const key = entryKey(prepared.entity.value, prepared.field.value)
    if (seen.has(key)) {
      truncated = true
      continue
    }
    if (kept.length >= MAX_ENTRIES_PER_KIND) {
      truncated = true
      continue
    }
    seen.add(key)
    kept.push({
      entity: prepared.entity.value,
      field: prepared.field.value,
      value: prepared.value.value,
      provenance,
    })
  }
  return { entries: kept, truncated }
}

export function boundDirtyEntries(entries: PageContextDirtyEntry[]): { entries: PageContextDirtyEntry[]; truncated: boolean } {
  const seen = new Set<string>()
  const kept: PageContextDirtyEntry[] = []
  let truncated = false
  for (const entry of entries) {
    const prepared = prepareEntry(entry.entity, entry.field, entry.value, true)
    if (!prepared) continue
    if (prepared.truncated) truncated = true
    if (!prepared.valid) {
      truncated = true
      continue
    }
    const key = entryKey(prepared.entity.value, prepared.field.value)
    if (seen.has(key)) {
      truncated = true
      continue
    }
    if (kept.length >= MAX_ENTRIES_PER_KIND) {
      truncated = true
      continue
    }
    seen.add(key)
    kept.push({ entity: prepared.entity.value, field: prepared.field.value, value: prepared.value.value })
  }
  return { entries: kept, truncated }
}

function serializedByteLength(value: string): number {
  return new TextEncoder().encode(value).length
}

function fitSerializedSize(payload: PageContext): PageContext {
  const next: PageContext = {
    ...payload,
    params: { ...payload.params },
    entities: [...payload.entities],
    dirty: payload.dirty.map(entry => ({ ...entry })),
    visible: payload.visible.map(entry => ({ ...entry })),
    typed: payload.typed.map(entry => ({ ...entry })),
  }
  const exceeds = () => serializedByteLength(JSON.stringify(next)) > MAX_SERIALIZED_BYTES
  const markTruncated = () => {
    next.truncated = true
  }
  while (exceeds()) {
    if (next.visible.length > 0) {
      next.visible.pop()
      markTruncated()
      continue
    }
    if (next.typed.length > 0) {
      next.typed.pop()
      markTruncated()
      continue
    }
    const paramKeys = Object.keys(next.params)
    const lastParamKey = paramKeys.at(-1)
    if (lastParamKey !== undefined) {
      delete next.params[lastParamKey]
      markTruncated()
      continue
    }
    if (next.entities.length > 0) {
      next.entities.pop()
      markTruncated()
      continue
    }
    next.dirty.pop()
    markTruncated()
  }
  return next
}

export function boundPageContextPayload(base: PageContext): PageContext {
  const route = isSensitiveValue(base.route)
    ? { value: '', truncated: false }
    : boundText(base.route, MAX_ROUTE_LENGTH)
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
  return element.closest('[data-assistant-context="off"], [data-sensitive], [data-assistant-ignore]') !== null
}

function isActuallyVisible(element: Element): boolean {
  if (element.closest('[hidden], [aria-hidden="true"]') !== null) return false
  let node: Element | null = element
  while (node) {
    const inlineStyle = (node as HTMLElement).style
    if (inlineStyle && (inlineStyle.display === 'none' || inlineStyle.visibility === 'hidden' || inlineStyle.visibility === 'collapse' || inlineStyle.opacity === '0')) {
      return false
    }
    const style = window.getComputedStyle(node)
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || style.opacity === '0') {
      return false
    }
    node = node.parentElement
  }
  return true
}

function resolveDomScope(root: ParentNode | null | undefined): ParentNode | null {
  if (!root) return null
  if (root instanceof Document) {
    const main = root.querySelector('main')
    if (main) return main
    return root.body
  }
  return root
}

function labelTextFor(element: Element, root: ParentNode): string {
  const labels = (element as HTMLInputElement).labels
  if (labels && labels.length > 0) {
    return Array.from(labels).map(label => label.textContent).join(' ')
  }
  const labelledBy = element.getAttribute('aria-labelledby')
  if (labelledBy) {
    const parts: string[] = []
    for (const id of labelledBy.trim().split(/\s+/)) {
      const target = root.querySelector(`#${id.replace(/[^a-zA-Z0-9_-]/g, '')}`)
      if (target) {
        parts.push(target.textContent ?? '')
      }
    }
    if (parts.length > 0) return parts.join(' ')
  }
  const id = element.getAttribute('id')
  if (id) {
    const label = Array.from(root.querySelectorAll('label')).find(item => item.getAttribute('for') === id)
    if (label?.textContent) return label.textContent
  }
  return ''
}

function fieldDescriptor(element: Element, root: ParentNode, rawField: string): string {
  return [
    rawField,
    labelTextFor(element, root),
    element.getAttribute('name'),
    element.getAttribute('id'),
    element.getAttribute('aria-label'),
    element.getAttribute('placeholder'),
    element.getAttribute('title'),
  ].join(' ')
}

function isSensitiveAutocomplete(autocomplete: string): boolean {
  const tokens = autocomplete.toLowerCase().split(/\s+/).filter(Boolean)
  return tokens.some(token => token.startsWith('cc-') || SENSITIVE_AUTOCOMPLETE_TOKENS.has(token))
}

function deriveFieldName(element: Element, root: ParentNode, index: number): string {
  const explicit = (element as HTMLElement).dataset.assistantField
  if (explicit?.trim()) return explicit.trim()
  const label = labelTextFor(element, root) || element.getAttribute('aria-label') || element.getAttribute('placeholder')
  const normalized = (label ?? '').trim().replace(/\s+/g, '_').toLowerCase()
  if (normalized) return normalized
  const name = element.getAttribute('name') || element.getAttribute('id')
  if (name?.trim()) return name.trim()
  return `field_${index}`
}

function readControlValue(element: Element): string | null {
  const tag = element.tagName.toLowerCase()
  if (tag === 'input') {
    const input = element as HTMLInputElement
    if (!SAFE_INPUT_TYPES.has(input.type) || input.disabled || input.readOnly) return null
    return input.value
  }
  if (tag === 'textarea') {
    const textarea = element as HTMLTextAreaElement
    if (textarea.disabled || textarea.readOnly) return null
    return textarea.value
  }
  if (tag === 'select') {
    const select = element as HTMLSelectElement
    if (select.disabled) return null
    return select.value
  }
  return null
}

function readDraftElement(
  element: Element,
  root: ParentNode,
  index: number,
  defaultEntity: string,
  requireExplicitField = false,
): DomCollectedDraft | null {
  if (isExcludedElement(element) || !isActuallyVisible(element)) return null
  const dataset = (element as HTMLElement).dataset
  if (requireExplicitField && !dataset.assistantField?.trim()) return null
  const rawValue = readControlValue(element)
  if (rawValue === null) return null
  const field = deriveFieldName(element, root, index)
  const autocomplete = element.getAttribute('autocomplete') ?? ''
  if (isSensitiveAutocomplete(autocomplete)) return null
  if (isSensitivePageContextEntry(fieldDescriptor(element, root, field), rawValue)) return null
  const entity = dataset.assistantEntity?.trim() || defaultEntity
  if (isSensitiveEntity(entity)) return null
  return {
    entity,
    field,
    value: rawValue,
    dirty: dataset.assistantDirty === 'true',
  }
}

export function collectOptInDomState(root: ParentNode | null | undefined, defaultEntity = ''): {
  visible: DomVisibleEntry[]
  drafts: DomCollectedDraft[]
} {
  const scope = resolveDomScope(root)
  if (!scope) return { visible: [], drafts: [] }
  const visible: DomVisibleEntry[] = []
  for (const element of Array.from(scope.querySelectorAll('[data-assistant-context="visible"]'))) {
    if (isExcludedElement(element) || !isActuallyVisible(element)) continue
    const dataset = (element as HTMLElement).dataset
    const rawField = dataset.assistantField
    if (!rawField?.trim()) continue
    const rawText = element.textContent
    if (!rawText) continue
    const rawValue = rawText.replace(/\s+/g, ' ').trim()
    if (!rawValue) continue
    const field = rawField.trim()
    const entity = dataset.assistantEntity?.trim() || defaultEntity
    if (isSensitiveEntity(entity) || isSensitivePageContextEntry(field, rawValue)) continue
    visible.push({ entity, field, value: rawValue })
  }
  const drafts: DomCollectedDraft[] = []
  for (const element of Array.from(scope.querySelectorAll('[data-assistant-context="draft"]'))) {
    const draft = readDraftElement(element, scope, drafts.length, defaultEntity, true)
    if (draft) drafts.push(draft)
  }
  return { visible, drafts }
}

function collectDefaultDomState(root: ParentNode | null | undefined, defaultEntity: string): {
  visible: DomVisibleEntry[]
  drafts: DomCollectedDraft[]
} {
  const scope = resolveDomScope(root)
  if (!scope) return { visible: [], drafts: [] }
  const visible: DomVisibleEntry[] = []
  let headingIndex = 0
  for (const element of Array.from(scope.querySelectorAll('h1, h2, h3'))) {
    if (isExcludedElement(element) || !isActuallyVisible(element)) continue
    const rawText = (element.textContent as string).replace(/\s+/g, ' ').trim()
    if (!rawText) continue
    if (isSensitiveValue(rawText)) continue
    const level = element.tagName.toLowerCase()
    visible.push({ entity: defaultEntity, field: `heading.${level}.${headingIndex}`, value: rawText })
    headingIndex += 1
    if (headingIndex >= 8) break
  }
  const drafts: DomCollectedDraft[] = []
  const controls = Array.from(scope.querySelectorAll('input, textarea, select'))
  for (const element of controls) {
    if (element.closest('[data-assistant-context="draft"]') !== null) continue
    const draft = readDraftElement(element, scope, drafts.length, defaultEntity)
    if (draft) drafts.push(draft)
  }
  return { visible, drafts }
}

function defaultEntityFor(base: PageContext): string {
  return base.entities[0] ?? base.dirty[0]?.entity ?? ''
}

function mergeEntities(base: PageContext, registry: DraftRegistration[], visible: DomVisibleEntry[], drafts: DomCollectedDraft[]): string[] {
  const entities: string[] = []
  const add = (entity: string): void => {
    const trimmed = entity.trim()
    if (!trimmed) return
    if (!entities.includes(trimmed)) entities.push(trimmed)
  }
  for (const entity of base.entities) add(entity)
  for (const entry of base.dirty) add(entry.entity)
  for (const entry of base.visible) add(entry.entity)
  for (const entry of base.typed) add(entry.entity)
  for (const entry of registry) add(entry.entity)
  for (const entry of visible) add(entry.entity)
  for (const entry of drafts) add(entry.entity)
  return entities
}

function mergeVisibleEntries(
  baseEntries: PageContextValue[],
  registry: VisibleRegistration[],
  domEntries: DomVisibleEntry[],
  defaultEntity: string,
): PageContextValue[] {
  const merged: PageContextValue[] = []
  const seen = new Set<string>()
  const all = [
    ...baseEntries.map(entry => ({ entity: entry.entity || defaultEntity, field: entry.field, value: entry.value })),
    ...registry.map(entry => ({ entity: entry.entity || defaultEntity, field: entry.field, value: entry.value })),
    ...domEntries.map(entry => ({ entity: entry.entity || defaultEntity, field: entry.field, value: entry.value })),
  ]
  for (const entry of all) {
    const key = entryKey(entry.entity, entry.field)
    if (seen.has(key)) continue
    seen.add(key)
    merged.push({ entity: entry.entity, field: entry.field, value: entry.value, provenance: 'browser_observed' })
  }
  return merged
}

function mergeDraftEntries(
  base: PageContext,
  registry: DraftRegistration[],
  dom: DomCollectedDraft[],
  defaultEntity: string,
): DraftRegistration[] {
  const merged: DraftRegistration[] = []
  const seen = new Set<string>()
  const baseDrafts: DraftRegistration[] = base.typed.map(entry => ({
    entity: entry.entity || defaultEntity,
    field: entry.field,
    value: entry.value,
    dirty: false,
  }))
  const normalizedRegistry = registry.map(entry => ({ ...entry, entity: entry.entity || defaultEntity }))
  for (const entry of [...baseDrafts, ...normalizedRegistry, ...dom]) {
    const key = entryKey(entry.entity, entry.field)
    if (seen.has(key)) continue
    seen.add(key)
    merged.push(entry)
  }
  return merged
}

function buildDirtyEntries(drafts: DraftRegistration[], defaultEntity: string, lastSent: Record<string, string>): PageContextDirtyEntry[] {
  const dirty: PageContextDirtyEntry[] = []
  for (const draft of drafts) {
    const entity = draft.entity || defaultEntity
    if (!entity) continue
    const baseline = lastSent[entryKey(entity, draft.field)]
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
  const scopeRoute = ref<string | null>(null)
  const scopeEntities = ref<string[]>([])
  const sessionId = ref<string | null>(null)

  function dropStaleRegistrations(allowedEntities: string[]): void {
    const allowed = new Set(allowedEntities)
    const nextVisible = { ...visibleRegistrations.value }
    for (const [key, entry] of Object.entries(nextVisible)) {
      if (entry.entity && !allowed.has(entry.entity)) delete nextVisible[key]
    }
    visibleRegistrations.value = nextVisible
    const nextDrafts = { ...draftRegistrations.value }
    for (const [key, entry] of Object.entries(nextDrafts)) {
      if (entry.entity && !allowed.has(entry.entity)) delete nextDrafts[key]
    }
    draftRegistrations.value = nextDrafts
  }

  function syncScope(base: PageContext, currentSessionId?: string): void {
    const entities = [...base.entities].sort((a, b) => a.localeCompare(b))
    if (scopeRoute.value === null) {
      scopeRoute.value = base.route
      scopeEntities.value = entities
    } else if (scopeRoute.value !== base.route) {
      visibleRegistrations.value = {}
      draftRegistrations.value = {}
      lastSent.value = {}
      scopeRoute.value = base.route
      scopeEntities.value = entities
    } else if (scopeEntities.value.join('\u0000') !== entities.join('\u0000')) {
      lastSent.value = {}
      dropStaleRegistrations(entities)
      scopeEntities.value = entities
    }
    if (currentSessionId !== undefined) {
      if (sessionId.value === null) {
        sessionId.value = currentSessionId
      } else if (sessionId.value !== currentSessionId) {
        lastSent.value = {}
        sessionId.value = currentSessionId
      }
    }
  }

  function clearRegistration(registry: typeof visibleRegistrations | typeof draftRegistrations, key: string): void {
    if (!(key in registry.value)) return
    const next = { ...registry.value }
    delete next[key]
    registry.value = next
  }

  function setVisibleField(field: string, value: string | null, options: { entity?: string } = {}): void {
    const trimmed = field.trim()
    if (!trimmed) return
    const entity = options.entity?.trim() ?? ''
    const key = entryKey(entity, trimmed)
    if (value === null || isSensitiveEntity(entity) || isSensitivePageContextEntry(trimmed, value)) {
      clearRegistration(visibleRegistrations, key)
      return
    }
    visibleRegistrations.value = {
      ...visibleRegistrations.value,
      [key]: { entity, field: trimmed, value },
    }
  }

  function setDraftField(field: string, value: string, options: { entity?: string; dirty?: boolean } = {}): void {
    const trimmed = field.trim()
    if (!trimmed) return
    const entity = options.entity?.trim() ?? ''
    const key = entryKey(entity, trimmed)
    if (isSensitiveEntity(entity) || isSensitivePageContextEntry(trimmed, value)) {
      clearRegistration(draftRegistrations, key)
      return
    }
    draftRegistrations.value = {
      ...draftRegistrations.value,
      [key]: { entity, field: trimmed, value, dirty: options.dirty === true },
    }
  }

  function clearDraftField(field: string, entity = ''): void {
    const trimmed = field.trim()
    const trimmedEntity = entity.trim()
    clearRegistration(draftRegistrations, entryKey(trimmedEntity, trimmed))
  }

  function collect(base: PageContext, root?: ParentNode | null, options: { sessionId?: string } = {}): PageContext {
    syncScope(base, options.sessionId)
    const scopedRoot = root === undefined ? document : root
    const defaultEntity = defaultEntityFor(base)
    const optIn = collectOptInDomState(scopedRoot, defaultEntity)
    const defaults = collectDefaultDomState(scopedRoot, defaultEntity)
    const domVisible = [...optIn.visible, ...defaults.visible]
    const domDrafts = [...optIn.drafts, ...defaults.drafts]
    const entities = mergeEntities(base, Object.values(draftRegistrations.value), domVisible, domDrafts)
    const visible = mergeVisibleEntries(base.visible, Object.values(visibleRegistrations.value), domVisible, defaultEntity)
    const drafts = mergeDraftEntries(base, Object.values(draftRegistrations.value), domDrafts, defaultEntity)
    const dirtyFromDrafts = buildDirtyEntries(drafts, defaultEntity, lastSent.value)
    return boundPageContextPayload({
      ...base,
      schema_version: PAGE_CONTEXT_SCHEMA_VERSION,
      entities,
      visible,
      typed: drafts.map(draft => ({
        entity: draft.entity,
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
      next[entryKey(entry.entity, entry.field)] = entry.value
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
