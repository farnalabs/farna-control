import { beforeEach, afterEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import {
  MAX_SERIALIZED_BYTES,
  boundDirtyEntries,
  boundPageContextPayload,
  boundValueEntries,
  collectOptInDomState,
  isSensitiveFieldName,
  isSensitivePageContextEntry,
  isSensitiveValue,
  useAssistantPageContextStore,
} from '../composables/usePageContextCollector'
import type { PageContext } from '../types/assistant'

function baseContext(overrides: Partial<PageContext> = {}): PageContext {
  return {
    schema_version: 1,
    route: 'pipeline-editor',
    params: { pipelineId: 'p1' },
    entities: ['pipeline:p1'],
    visible: [],
    typed: [],
    dirty: [],
    truncated: false,
    ...overrides,
  }
}

function longValue(prefix: string, length = 500): string {
  return (prefix + 'x'.repeat(length)).slice(0, length)
}

describe('page context collector helpers', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    document.body.innerHTML = ''
  })

  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('detects sensitive field names and values', () => {
    expect(isSensitiveFieldName('password')).toBe(true)
    expect(isSensitiveFieldName('api_key')).toBe(true)
    expect(isSensitiveFieldName('display_name')).toBe(false)
    expect(isSensitiveValue('\u25cf\u25cf\u25cf\u25cf')).toBe(true)
    expect(isSensitiveValue('Bearer abc')).toBe(true)
    expect(isSensitiveValue('sk-1234567890')).toBe(true)
    expect(isSensitiveValue('plain text')).toBe(false)
    expect(isSensitivePageContextEntry('token', '')).toBe(true)
    expect(isSensitivePageContextEntry('title', '\u2022\u2022\u2022')).toBe(true)
    expect(isSensitivePageContextEntry('title', 'Hello')).toBe(false)
  })

  it('bounds value entries and marks truncation', () => {
    const result = boundValueEntries(
      [
        { field: 'f'.repeat(200), value: longValue('v ', 600) },
        { field: '', value: 'empty-field' },
        { field: 'password', value: 'secret' },
        { field: 'dup', value: 'first' },
        { field: 'dup', value: 'second' },
        ...Array.from({ length: 31 }, (_, index) => ({ field: `entry-${index}`, value: 'ok' })),
      ],
      'browser_observed',
    )
    expect(result.truncated).toBe(true)
    expect(result.entries).toHaveLength(30)
    expect(result.entries[0].field.endsWith('…[truncated]')).toBe(true)
    expect(result.entries[0].value.endsWith('…[truncated]')).toBe(true)
    expect(result.entries.some(entry => entry.field === 'password')).toBe(false)
    expect(result.entries.filter(entry => entry.field === 'dup')).toHaveLength(1)
    expect(result.entries[1].provenance).toBe('browser_observed')
  })

  it('bounds dirty entries and marks truncation', () => {
    const result = boundDirtyEntries([
      { entity: 'e'.repeat(200), field: 'f'.repeat(200), value: longValue('v ', 600) },
      { entity: '', field: 'name', value: 'a' },
      { entity: 'pipeline:p1', field: '', value: 'a' },
      { entity: 'pipeline:p1', field: 'password', value: 'secret' },
      { entity: 'pipeline:p1', field: 'name', value: 'first' },
      { entity: 'pipeline:p1', field: 'name', value: 'second' },
      ...Array.from({ length: 31 }, (_, index) => ({ entity: 'pipeline:p1', field: `field-${index}`, value: 'ok' })),
    ])
    expect(result.truncated).toBe(true)
    expect(result.entries).toHaveLength(30)
    expect(result.entries[0].entity.endsWith('…[truncated]')).toBe(true)
    expect(result.entries[0].field.endsWith('…[truncated]')).toBe(true)
    expect(result.entries[0].value.endsWith('…[truncated]')).toBe(true)
    expect(result.entries.filter(entry => entry.field === 'name')).toHaveLength(1)
    expect(result.entries.some(entry => entry.field === 'password')).toBe(false)
  })

  it('bounds params, entities and route while setting the truncated flag', () => {
    const params: Record<string, string> = {
      '': 'empty-key',
      ['k'.repeat(100)]: 'ok',
      long: 'v'.repeat(400),
    }
    for (let index = 0; index < 18; index++) {
      params[`key-${index}`] = `value-${index}`
    }
    const entities = ['', 'e'.repeat(200), ...Array.from({ length: 21 }, (_, index) => `pipeline:${index}`)]
    const payload = boundPageContextPayload(baseContext({
      route: 'r'.repeat(500),
      params,
      entities,
    }))
    expect(payload.truncated).toBe(true)
    expect(payload.route.endsWith('…[truncated]')).toBe(true)
    expect(Object.keys(payload.params)).toHaveLength(19)
    expect(payload.params['']).toBeUndefined()
    expect(payload.params.long.endsWith('…[truncated]')).toBe(true)
    expect(Object.keys(payload.params).some(key => key.endsWith('…[truncated]'))).toBe(true)
    expect(payload.entities).toHaveLength(19)
    expect(payload.entities[0].endsWith('…[truncated]')).toBe(true)
    expect(payload.entities.some(entity => entity.length > 120)).toBe(false)
  })

  it('trims entries to fit the serialized byte budget across dirty, visible and typed lists', () => {
    const dirtyEntries = Array.from({ length: 30 }, (_, index) => ({
      entity: `pipeline:${index}-${'e'.repeat(80)}`,
      field: `field-${index}-${'f'.repeat(80)}`,
      value: longValue('v ', 500),
    }))
    const dirtyPayload = boundPageContextPayload(baseContext({ dirty: dirtyEntries }))
    expect(dirtyPayload.truncated).toBe(true)
    expect(dirtyPayload.dirty.length).toBeLessThan(30)
    expect(new TextEncoder().encode(JSON.stringify(dirtyPayload)).length).toBeLessThanOrEqual(MAX_SERIALIZED_BYTES)

    const visible = Array.from({ length: 10 }, (_, index) => ({
      field: `visible-${index}`,
      value: longValue('v ', 500),
      provenance: 'browser_observed' as const,
    }))
    const typed = Array.from({ length: 30 }, (_, index) => ({
      field: `typed-${index}`,
      value: longValue('v ', 500),
      provenance: 'user_typed' as const,
    }))
    const mixedPayload = boundPageContextPayload(baseContext({ visible, typed }))
    expect(mixedPayload.truncated).toBe(true)
    expect(mixedPayload.visible.length).toBeLessThan(10)
    expect(mixedPayload.typed.length).toBeLessThan(30)
    expect(new TextEncoder().encode(JSON.stringify(mixedPayload)).length).toBeLessThanOrEqual(MAX_SERIALIZED_BYTES)

    const smallPayload = boundPageContextPayload(baseContext())
    expect(smallPayload.truncated).toBe(false)
    expect(smallPayload.route).toBe('pipeline-editor')
  })

  it('flags truncation for visible, typed and dirty entries', () => {
    const payload = boundPageContextPayload(baseContext({
      visible: [{ field: 'visible-name', value: longValue('v ', 600), provenance: 'browser_observed' }],
      typed: [{ field: 'typed-name', value: longValue('t ', 600), provenance: 'user_typed' }],
      dirty: [{ entity: 'pipeline:p1', field: 'dirty-name', value: longValue('d ', 600) }],
    }))
    expect(payload.truncated).toBe(true)
    expect(payload.visible[0].value.endsWith('…[truncated]')).toBe(true)
    expect(payload.typed[0].value.endsWith('…[truncated]')).toBe(true)
    expect(payload.dirty[0].value.endsWith('…[truncated]')).toBe(true)
  })

  it('registry setters filter sensitive data and support clearing', () => {
    const store = useAssistantPageContextStore()
    store.setVisibleField('status', 'Running')
    store.setVisibleField('status', 'Completed')
    store.setVisibleField('password', 'secret')
    store.setVisibleField('   ', 'ignored')
    expect(store.visibleRegistrations.status).toEqual({ field: 'status', value: 'Completed' })
    expect(store.visibleRegistrations.password).toBeUndefined()
    store.setVisibleField('status', null)
    expect(store.visibleRegistrations.status).toBeUndefined()
    store.setVisibleField('missing', null)
    expect(store.visibleRegistrations.missing).toBeUndefined()

    store.setDraftField('name', 'Draft', { entity: ' pipeline:p1 ', dirty: true })
    store.setDraftField('token', 'secret')
    store.setDraftField('  ', 'ignored')
    expect(store.draftRegistrations.name).toEqual({ field: 'name', value: 'Draft', entity: 'pipeline:p1', dirty: true })
    expect(store.draftRegistrations.token).toBeUndefined()
    store.clearDraftField('name')
    expect(store.draftRegistrations.name).toBeUndefined()
    store.clearDraftField('name')
    expect(store.draftRegistrations.name).toBeUndefined()
  })

  it('collects registered, base and opted-in DOM state with deduplication', () => {
    const store = useAssistantPageContextStore()
    store.setVisibleField('status', 'Running')
    store.setDraftField('name', 'Draft', { entity: 'pipeline:p1' })

    const container = document.createElement('div')
    container.innerHTML = `
      <span data-assistant-context="visible" data-assistant-field="status">Ignored duplicate</span>
      <span data-assistant-context="visible" data-assistant-field="count">12 items</span>
      <span data-assistant-context="visible" data-assistant-field="empty">   </span>
      <span data-assistant-context="visible" data-assistant-field="blank"></span>
      <span data-assistant-context="visible" data-assistant-field="   ">Whitespace field</span>
      <span data-assistant-context="visible">No field</span>
      <div data-assistant-context="off"><span data-assistant-context="visible" data-assistant-field="hidden">Hidden</span></div>
      <div data-sensitive><span data-assistant-context="visible" data-assistant-field="sensitive">Secret</span></div>
    `
    const input = document.createElement('input')
    input.setAttribute('data-assistant-context', 'draft')
    input.setAttribute('data-assistant-field', 'name')
    input.value = 'Dom draft'
    container.appendChild(input)

    const payload = store.collect(baseContext({
      visible: [{ field: 'status', value: 'Base', provenance: 'browser_observed' }],
      typed: [{ field: 'summary', value: 'Base typed', provenance: 'user_typed' }],
    }), container)
    expect(payload.visible).toEqual([
      { field: 'status', value: 'Base', provenance: 'browser_observed' },
      { field: 'count', value: '12 items', provenance: 'browser_observed' },
    ])
    expect(payload.typed).toEqual([
      { field: 'summary', value: 'Base typed', provenance: 'user_typed' },
      { field: 'name', value: 'Draft', provenance: 'user_typed' },
    ])
    expect(payload.dirty).toEqual([
      { entity: 'pipeline:p1', field: 'summary', value: 'Base typed' },
      { entity: 'pipeline:p1', field: 'name', value: 'Draft' },
    ])
  })

  it('skips dirty entries when no entity is available and uses the default entity otherwise', () => {
    const store = useAssistantPageContextStore()
    store.setDraftField('orphan', 'value')
    const withoutEntity = store.collect(baseContext({ entities: [] }))
    expect(withoutEntity.typed).toEqual([{ field: 'orphan', value: 'value', provenance: 'user_typed' }])
    expect(withoutEntity.dirty).toEqual([])

    store.clearDraftField('orphan')
    store.setDraftField('name', 'Draft')
    const withDefault = store.collect(baseContext())
    expect(withDefault.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'Draft' }])
  })

  it('tracks dirty state from last sent baseline and explicit dirty flags', () => {
    const store = useAssistantPageContextStore()
    store.setDraftField('name', 'First', { entity: 'pipeline:p1' })
    const first = store.collect(baseContext())
    expect(first.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First' }])
    store.markSent(first)

    const unchanged = store.collect(baseContext())
    expect(unchanged.dirty).toEqual([])

    store.setDraftField('name', 'First', { entity: 'pipeline:p1', dirty: true })
    const forced = store.collect(baseContext())
    expect(forced.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First' }])

    store.setDraftField('name', 'Second', { entity: 'pipeline:p1' })
    const changed = store.collect(baseContext())
    expect(changed.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'Second' }])
  })

  it('uses the document as the default DOM root and accepts an explicit null root', () => {
    const store = useAssistantPageContextStore()
    const span = document.createElement('span')
    span.setAttribute('data-assistant-context', 'visible')
    span.setAttribute('data-assistant-field', 'title')
    span.textContent = 'Page title'
    document.body.appendChild(span)

    const fromDocument = store.collect(baseContext())
    expect(fromDocument.visible).toEqual([{ field: 'title', value: 'Page title', provenance: 'browser_observed' }])

    const fromNull = store.collect(baseContext(), null)
    expect(fromNull.visible).toEqual([])
  })

  it('collects only opted-in visible and draft controls and excludes sensitive inputs', () => {
    const container = document.createElement('div')

    const text = document.createElement('input')
    text.setAttribute('data-assistant-context', 'draft')
    text.setAttribute('data-assistant-field', 'name')
    text.setAttribute('data-assistant-entity', 'pipeline:p1')
    text.setAttribute('data-assistant-dirty', 'true')
    text.value = 'New name'

    const password = document.createElement('input')
    password.setAttribute('data-assistant-context', 'draft')
    password.setAttribute('data-assistant-field', 'password')
    password.type = 'password'
    password.value = 'secret'

    const checkbox = document.createElement('input')
    checkbox.setAttribute('data-assistant-context', 'draft')
    checkbox.setAttribute('data-assistant-field', 'enabled')
    checkbox.type = 'checkbox'

    const otp = document.createElement('input')
    otp.setAttribute('data-assistant-context', 'draft')
    otp.setAttribute('data-assistant-field', 'code')
    otp.setAttribute('autocomplete', 'one-time-code')
    otp.value = '123456'

    const sensitiveName = document.createElement('input')
    sensitiveName.setAttribute('data-assistant-context', 'draft')
    sensitiveName.setAttribute('data-assistant-field', 'label')
    sensitiveName.setAttribute('name', 'api_key')
    sensitiveName.value = 'value'

    const masked = document.createElement('textarea')
    masked.setAttribute('data-assistant-context', 'draft')
    masked.setAttribute('data-assistant-field', 'notes')
    masked.value = '\u25cf\u25cf\u25cf\u25cf'

    const textarea = document.createElement('textarea')
    textarea.setAttribute('data-assistant-context', 'draft')
    textarea.setAttribute('data-assistant-field', 'description')
    textarea.value = 'Details'

    const select = document.createElement('select')
    select.setAttribute('data-assistant-context', 'draft')
    select.setAttribute('data-assistant-field', 'visibility')
    const option = document.createElement('option')
    option.value = 'team'
    option.textContent = 'Team'
    select.appendChild(option)
    select.value = 'team'

    const unsupported = document.createElement('div')
    unsupported.setAttribute('data-assistant-context', 'draft')
    unsupported.setAttribute('data-assistant-field', 'div-field')
    unsupported.textContent = 'Not a control'

    const noField = document.createElement('input')
    noField.setAttribute('data-assistant-context', 'draft')
    noField.value = 'No field'

    const whitespaceField = document.createElement('input')
    whitespaceField.setAttribute('data-assistant-context', 'draft')
    whitespaceField.setAttribute('data-assistant-field', '   ')
    whitespaceField.value = 'Whitespace field'

    const excluded = document.createElement('div')
    excluded.setAttribute('data-assistant-context', 'off')
    const excludedInput = document.createElement('input')
    excludedInput.setAttribute('data-assistant-context', 'draft')
    excludedInput.setAttribute('data-assistant-field', 'hidden')
    excludedInput.value = 'hidden'
    excluded.appendChild(excludedInput)

    container.append(text, password, checkbox, otp, sensitiveName, masked, textarea, select, unsupported, noField, whitespaceField, excluded)

    const result = collectOptInDomState(container)
    expect(result.drafts).toEqual([
      { field: 'name', value: 'New name', entity: 'pipeline:p1', dirty: true },
      { field: 'description', value: 'Details', entity: '', dirty: false },
      { field: 'visibility', value: 'team', entity: '', dirty: false },
    ])

    const empty = collectOptInDomState(null)
    expect(empty.visible).toEqual([])
    expect(empty.drafts).toEqual([])
  })
})
