import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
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
    params: { id: 'p1' },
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

  it('detects sensitive field names and values across bypass classes', () => {
    expect(isSensitiveFieldName('password')).toBe(true)
    expect(isSensitiveFieldName('api_key')).toBe(true)
    expect(isSensitiveFieldName('user_pin')).toBe(true)
    expect(isSensitiveFieldName('pinCode')).toBe(true)
    expect(isSensitiveFieldName('access_key')).toBe(true)
    expect(isSensitiveFieldName('signing_key')).toBe(true)
    expect(isSensitiveFieldName('encryption_key')).toBe(true)
    expect(isSensitiveFieldName('oauth_client')).toBe(true)
    expect(isSensitiveFieldName('jwt')).toBe(true)
    expect(isSensitiveFieldName('pwd')).toBe(true)
    expect(isSensitiveFieldName('display_name')).toBe(false)
    expect(isSensitiveFieldName('pipelineName')).toBe(false)
    expect(isSensitiveValue('\u25cf\u25cf\u25cf\u25cf')).toBe(true)
    expect(isSensitiveValue('\u2022\u2022')).toBe(true)
    expect(isSensitiveValue('**masked**')).toBe(true)
    expect(isSensitiveValue('Bearer abc')).toBe(true)
    expect(isSensitiveValue('bearer abc')).toBe(true)
    expect(isSensitiveValue('basic xyz')).toBe(true)
    expect(isSensitiveValue('sk-1234567890')).toBe(true)
    expect(isSensitiveValue('prefix sk_live_SECRET suffix')).toBe(true)
    expect(isSensitiveValue('AKIAIOSFODNN7EXAMPLE')).toBe(true)
    expect(isSensitiveValue('xoxb-1234')).toBe(true)
    expect(isSensitiveValue('gho_1234')).toBe(true)
    expect(isSensitiveValue('ghs_1234')).toBe(true)
    expect(isSensitiveValue('glpat-1234')).toBe(true)
    expect(isSensitiveValue('AIzaSy1234567890')).toBe(true)
    expect(isSensitiveValue('q=1&secret=foo')).toBe(true)
    expect(isSensitiveValue('plain text')).toBe(false)
    expect(isSensitivePageContextEntry('token', '')).toBe(true)
    expect(isSensitivePageContextEntry('title', '\u2022\u2022')).toBe(true)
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
    expect(result.entries[0].entity).toBe('')
    expect(result.entries[0].field.endsWith('…[truncated]')).toBe(true)
    expect(result.entries[0].value.endsWith('…[truncated]')).toBe(true)
    expect(result.entries.some(entry => entry.field === 'password')).toBe(false)
    expect(result.entries.filter(entry => entry.field === 'dup')).toHaveLength(1)
    expect(result.entries[1].provenance).toBe('browser_observed')
  })

  it('omits sensitive raw suffixes even when the stored value would be truncated', () => {
    const result = boundValueEntries(
      [
        { field: `${'a'.repeat(130)}_password`, value: 'typed secret' },
        { field: 'notes', value: `${'x'.repeat(600)}sk_live_SUFFIXSECRET` },
        { field: 'safe', value: 'ordinary note' },
      ],
      'user_typed',
    )
    expect(result.entries).toHaveLength(1)
    expect(result.entries[0].field).toBe('safe')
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

  it('filters sensitive route, params and entities on the client', () => {
    const payload = boundPageContextPayload(baseContext({
      route: 'bearer abc',
      params: { token: 'abc', ok: 'fine', q: 'sk_live_SECRET' },
      entities: ['pipeline:p1', 'team:secret', 'team:password'],
    }))
    expect(payload.route).toBe('')
    expect(payload.params).toEqual({ ok: 'fine' })
    expect(payload.entities).toEqual(['pipeline:p1'])
  })

  it('keeps dirty entries ahead of large visible and typed summaries when fitting the byte budget', () => {
    const dirtyEntries = [{
      entity: 'pipeline:p1',
      field: 'name',
      value: 'Dirty value',
    }]
    const visible = Array.from({ length: 10 }, (_, index) => ({
      entity: 'pipeline:p1',
      field: `visible-${index}`,
      value: longValue('v ', 500),
      provenance: 'browser_observed' as const,
    }))
    const typed = Array.from({ length: 30 }, (_, index) => ({
      entity: 'pipeline:p1',
      field: `typed-${index}`,
      value: longValue('t ', 500),
      provenance: 'user_typed' as const,
    }))
    const mixedPayload = boundPageContextPayload(baseContext({ visible, typed, dirty: dirtyEntries }))
    expect(mixedPayload.truncated).toBe(true)
    expect(mixedPayload.dirty).toEqual(dirtyEntries)
    expect(mixedPayload.visible.length).toBeLessThan(10)
    expect(mixedPayload.typed.length).toBeLessThan(30)
    expect(new TextEncoder().encode(JSON.stringify(mixedPayload)).length).toBeLessThanOrEqual(MAX_SERIALIZED_BYTES)

    const dirtyOnly = boundPageContextPayload(baseContext({
      dirty: Array.from({ length: 30 }, (_, index) => ({
        entity: `pipeline:${index}-${'e'.repeat(80)}`,
        field: `field-${index}-${'f'.repeat(80)}`,
        value: longValue('v ', 500),
      })),
    }))
    expect(dirtyOnly.truncated).toBe(true)
    expect(dirtyOnly.dirty.length).toBeLessThan(30)
    expect(new TextEncoder().encode(JSON.stringify(dirtyOnly)).length).toBeLessThanOrEqual(MAX_SERIALIZED_BYTES)

    const smallPayload = boundPageContextPayload(baseContext())
    expect(smallPayload.truncated).toBe(false)
    expect(smallPayload.route).toBe('pipeline-editor')
  })

  it('fits multibyte params and structure fields inside the serialized byte bound', () => {
    const params: Record<string, string> = {}
    for (let index = 0; index < 20; index++) {
      params[`key-${index}-${'界'.repeat(12)}`] = '界'.repeat(256)
    }
    const payload = boundPageContextPayload(baseContext({
      route: `pipeline-${'界'.repeat(120)}`,
      params,
      entities: Array.from({ length: 20 }, (_, index) => `pipeline:${'界'.repeat(30)}-${index}`),
    }))
    expect(payload.truncated).toBe(true)
    expect(new TextEncoder().encode(JSON.stringify(payload)).length).toBeLessThanOrEqual(MAX_SERIALIZED_BYTES)
    expect(Object.keys(payload.params).length).toBeLessThanOrEqual(20)
  })

  it('flags truncation for visible, typed and dirty entries', () => {
    const payload = boundPageContextPayload(baseContext({
      visible: [{ entity: 'pipeline:p1', field: 'visible-name', value: longValue('v ', 600), provenance: 'browser_observed' }],
      typed: [{ entity: 'pipeline:p1', field: 'typed-name', value: longValue('t ', 600), provenance: 'user_typed' }],
      dirty: [{ entity: 'pipeline:p1', field: 'dirty-name', value: longValue('d ', 600) }],
    }))
    expect(payload.truncated).toBe(true)
    expect(payload.visible[0].value.endsWith('…[truncated]')).toBe(true)
    expect(payload.typed[0].value.endsWith('…[truncated]')).toBe(true)
    expect(payload.dirty[0].value.endsWith('…[truncated]')).toBe(true)
  })

  it('registry setters filter sensitive data, replace superseded entries and support clearing', () => {
    const store = useAssistantPageContextStore()
    store.setVisibleField('status', 'Running')
    store.setVisibleField('status', 'Completed')
    store.setVisibleField('password', 'secret')
    store.setVisibleField('   ', 'ignored')
    expect(Object.values(store.visibleRegistrations)).toEqual([{ entity: '', field: 'status', value: 'Completed' }])
    expect(Object.values(store.visibleRegistrations).some(entry => entry.field === 'password')).toBe(false)
    store.setVisibleField('status', 'Bearer leaked')
    expect(Object.keys(store.visibleRegistrations)).toHaveLength(0)
    store.setVisibleField('status', null)
    expect(Object.keys(store.visibleRegistrations)).toHaveLength(0)
    store.setVisibleField('missing', null)
    expect(Object.keys(store.visibleRegistrations)).toHaveLength(0)

    store.setDraftField('name', 'Draft', { entity: ' pipeline:p1 ', dirty: true })
    store.setDraftField('token', 'secret')
    store.setDraftField('  ', 'ignored')
    expect(Object.values(store.draftRegistrations)).toEqual([
      { entity: 'pipeline:p1', field: 'name', value: 'Draft', dirty: true },
    ])
    store.setDraftField('name', 'sk_live_secret', { entity: 'pipeline:p1' })
    expect(Object.keys(store.draftRegistrations)).toHaveLength(0)
    store.setDraftField('name', 'Draft', { entity: 'pipeline:p1' })
    store.clearDraftField('  name  ', ' pipeline:p1 ')
    expect(Object.keys(store.draftRegistrations)).toHaveLength(0)
    store.clearDraftField('name')
    expect(Object.keys(store.draftRegistrations)).toHaveLength(0)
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
      visible: [{ entity: '', field: 'status', value: 'Base', provenance: 'browser_observed' }],
      typed: [{ entity: '', field: 'summary', value: 'Base typed', provenance: 'user_typed' }],
    }), container)
    expect(payload.visible).toEqual([
      { entity: 'pipeline:p1', field: 'status', value: 'Base', provenance: 'browser_observed' },
      { entity: 'pipeline:p1', field: 'count', value: '12 items', provenance: 'browser_observed' },
    ])
    expect(payload.typed).toEqual([
      { entity: 'pipeline:p1', field: 'summary', value: 'Base typed', provenance: 'user_typed' },
      { entity: 'pipeline:p1', field: 'name', value: 'Draft', provenance: 'user_typed' },
    ])
    expect(payload.dirty).toEqual([
      { entity: 'pipeline:p1', field: 'summary', value: 'Base typed' },
      { entity: 'pipeline:p1', field: 'name', value: 'Draft' },
    ])
  })

  it('skips dirty entries when no entity is available and uses the default entity otherwise', () => {
    const store = useAssistantPageContextStore()
    store.setDraftField('orphan', 'value')
    const withoutEntity = store.collect(baseContext({ entities: [] }), null)
    expect(withoutEntity.typed).toEqual([{ entity: '', field: 'orphan', value: 'value', provenance: 'user_typed' }])
    expect(withoutEntity.dirty).toEqual([])

    store.clearDraftField('orphan')
    store.setDraftField('name', 'Draft')
    const withDefault = store.collect(baseContext(), null)
    expect(withDefault.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'Draft' }])
  })

  it('tracks dirty state from the (entity, field) baseline and explicit dirty flags', () => {
    const store = useAssistantPageContextStore()
    store.setDraftField('name', 'First', { entity: 'pipeline:p1' })
    const first = store.collect(baseContext(), null)
    expect(first.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First' }])
    store.markSent(first)

    const unchanged = store.collect(baseContext(), null)
    expect(unchanged.dirty).toEqual([])

    store.setDraftField('name', 'First', { entity: 'pipeline:p1', dirty: true })
    const forced = store.collect(baseContext(), null)
    expect(forced.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First' }])

    store.setDraftField('name', 'Second', { entity: 'pipeline:p1' })
    const changed = store.collect(baseContext(), null)
    expect(changed.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'Second' }])
  })

  it('keys baselines by entity and field so two entities can share a field name', () => {
    const store = useAssistantPageContextStore()
    const base = baseContext({ entities: ['pipeline:p1', 'pipeline:p2'] })
    store.setDraftField('name', 'Pipeline one', { entity: 'pipeline:p1' })
    store.setDraftField('name', 'Pipeline two', { entity: 'pipeline:p2' })
    const first = store.collect(base, null)
    expect(first.typed).toHaveLength(2)
    expect(first.dirty).toEqual([
      { entity: 'pipeline:p1', field: 'name', value: 'Pipeline one' },
      { entity: 'pipeline:p2', field: 'name', value: 'Pipeline two' },
    ])
    store.markSent(first)
    const unchanged = store.collect(base, null)
    expect(unchanged.dirty).toEqual([])
    store.setDraftField('name', 'Pipeline two changed', { entity: 'pipeline:p2' })
    const changed = store.collect(base, null)
    expect(changed.dirty).toEqual([
      { entity: 'pipeline:p2', field: 'name', value: 'Pipeline two changed' },
    ])
  })

  it('resets registrations and baselines on route change and baselines on session change', () => {
    const store = useAssistantPageContextStore()
    store.setDraftField('name', 'A', { entity: 'pipeline:p1' })
    const first = store.collect(baseContext(), null, { sessionId: 's1' })
    store.markSent(first)
    expect(store.collect(baseContext(), null, { sessionId: 's1' }).dirty).toEqual([])

    const newSession = store.collect(baseContext(), null, { sessionId: 's2' })
    expect(newSession.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'A' }])

    const runBase = baseContext({
      route: 'run-detail',
      params: { id: 'r1' },
      entities: ['run:r1'],
    })
    const navigated = store.collect(runBase, null, { sessionId: 's2' })
    expect(navigated.entities).toEqual(['run:r1'])
    expect(navigated.visible).toEqual([])
    expect(navigated.typed).toEqual([])
    expect(navigated.dirty).toEqual([])
  })

  it('collects safe default visible headings and form values from the rendered DOM', () => {
    const store = useAssistantPageContextStore()
    const container = document.createElement('div')
    container.innerHTML = `
      <h1>Pipeline editor</h1>
      <h2>Configuration</h2>
      <div hidden><h2>Hidden heading</h2></div>
      <div aria-hidden="true"><h2>Decorative heading</h2></div>
      <div style="display: none"><input data-assistant-field="hiddenField" value="hidden value"></div>
      <label for="team-name">Team name</label>
      <input id="team-name" type="text" value="Platform" data-assistant-entity="team:t1">
      <input type="hidden" data-assistant-field="hiddenInput" value="hidden">
      <input type="password" data-assistant-field="password" value="secret">
      <label for="deploy-key">API key</label>
      <input id="deploy-key" type="text" value="value">
      <textarea data-assistant-field="notes" aria-label="Notes">  keep spaces  </textarea>
    `
    const payload = store.collect(baseContext(), container)
    expect(payload.visible.map(entry => entry.value)).toEqual(['Pipeline editor', 'Configuration'])
    expect(payload.typed).toEqual([
      { entity: 'team:t1', field: 'team_name', value: 'Platform', provenance: 'user_typed' },
      { entity: 'pipeline:p1', field: 'notes', value: '  keep spaces  ', provenance: 'user_typed' },
    ])
    expect(payload.dirty).toEqual([
      { entity: 'team:t1', field: 'team_name', value: 'Platform' },
      { entity: 'pipeline:p1', field: 'notes', value: '  keep spaces  ' },
    ])
    expect(payload.entities).toEqual(['pipeline:p1', 'team:t1'])
  })

  it('does not collect sensitive, hidden or excluded DOM inputs and visible nodes', () => {
    const container = document.createElement('div')
    const password = document.createElement('input')
    password.type = 'password'
    password.value = 'secret'
    password.setAttribute('data-assistant-field', 'password')

    const hidden = document.createElement('input')
    hidden.type = 'hidden'
    hidden.value = 'secret'
    hidden.setAttribute('data-assistant-field', 'hiddenValue')

    const cc = document.createElement('input')
    cc.setAttribute('autocomplete', 'cc-number')
    cc.value = '4111111111111111'
    cc.setAttribute('data-assistant-field', 'card')

    const otp = document.createElement('input')
    otp.setAttribute('autocomplete', 'one-time-code')
    otp.value = '123456'
    otp.setAttribute('data-assistant-field', 'code')

    const secretNamed = document.createElement('input')
    secretNamed.setAttribute('name', 'client_secret')
    secretNamed.value = 'value'
    secretNamed.setAttribute('data-assistant-field', 'notes')

    const labelled = document.createElement('input')
    labelled.setAttribute('aria-label', 'Signing key')
    labelled.value = 'value'
    labelled.setAttribute('data-assistant-field', 'notes')

    const associated = document.createElement('input')
    associated.id = 'pass-field'
    associated.value = 'value'
    associated.setAttribute('data-assistant-field', 'notes')
    const label = document.createElement('label')
    label.setAttribute('for', 'pass-field')
    label.textContent = 'Password'

    const masked = document.createElement('textarea')
    masked.value = '\u2022\u2022\u2022\u2022'
    masked.setAttribute('data-assistant-field', 'notes')

    const sensitiveEntityInput = document.createElement('input')
    sensitiveEntityInput.value = 'value'
    sensitiveEntityInput.setAttribute('data-assistant-field', 'notes')
    sensitiveEntityInput.setAttribute('data-assistant-entity', 'team:secret')

    const sensitiveRegionInput = document.createElement('input')
    sensitiveRegionInput.value = 'value'
    sensitiveRegionInput.setAttribute('data-assistant-field', 'notes')
    const sensitiveRegion = document.createElement('div')
    sensitiveRegion.setAttribute('data-sensitive', '')
    sensitiveRegion.appendChild(sensitiveRegionInput)

    const hiddenRegionInput = document.createElement('input')
    hiddenRegionInput.value = 'value'
    hiddenRegionInput.setAttribute('data-assistant-field', 'notes')
    const hiddenRegion = document.createElement('div')
    hiddenRegion.setAttribute('aria-hidden', 'true')
    hiddenRegion.appendChild(hiddenRegionInput)

    const hiddenVisible = document.createElement('span')
    hiddenVisible.setAttribute('data-assistant-context', 'visible')
    hiddenVisible.setAttribute('data-assistant-field', 'status')
    hiddenVisible.textContent = 'Hidden status'
    const hiddenVisibleRegion = document.createElement('div')
    hiddenVisibleRegion.style.display = 'none'
    hiddenVisibleRegion.appendChild(hiddenVisible)

    container.append(
      password,
      hidden,
      cc,
      otp,
      secretNamed,
      labelled,
      associated,
      label,
      masked,
      sensitiveEntityInput,
      sensitiveRegion,
      hiddenRegion,
      hiddenVisibleRegion,
    )

    const result = collectOptInDomState(container)
    expect(result.drafts).toEqual([])
    expect(result.visible).toEqual([])
    const payload = useAssistantPageContextStore().collect(baseContext(), container)
    expect(payload.visible).toEqual([])
    expect(payload.typed).toEqual([])
    expect(payload.dirty).toEqual([])
  })

  it('uses the document as the default DOM root and accepts an explicit null root', () => {
    const store = useAssistantPageContextStore()
    const span = document.createElement('span')
    span.setAttribute('data-assistant-context', 'visible')
    span.setAttribute('data-assistant-field', 'title')
    span.textContent = 'Page title'
    document.body.appendChild(span)

    const fromDocument = store.collect(baseContext())
    expect(fromDocument.visible).toContainEqual({ entity: 'pipeline:p1', field: 'title', value: 'Page title', provenance: 'browser_observed' })

    const fromNull = store.collect(baseContext(), null)
    expect(fromNull.visible).toEqual([])
  })

  it('dedupes entities and truncates long entity names on value entries', () => {
    const longEntity = 'e'.repeat(200)
    const payload = boundPageContextPayload(baseContext({
      entities: ['pipeline:p1', 'pipeline:p1', longEntity, ''],
    }))
    expect(payload.entities).toHaveLength(2)
    expect(payload.entities[1].endsWith('…[truncated]')).toBe(true)

    const entries = boundValueEntries(
      [{ entity: longEntity, field: 'name', value: 'value' }],
      'user_typed',
    )
    expect(entries.truncated).toBe(true)
    expect(entries.entries[0].entity.endsWith('…[truncated]')).toBe(true)
  })

  it('skips disabled and read-only controls, resolves aria-labelledby, and derives name or indexed fields', () => {
    const container = document.createElement('div')
    container.innerHTML = `
      <span id="env-label">Environment</span>
      <input aria-labelledby="env-label" value="prod">
      <input aria-labelledby="missing-label" value="missing">
      <input id="no-label" value="identifier">
      <input name="owner_name" value="Dana">
      <input value="unnamed">
      <input data-assistant-field="disabled_field" value="nope" disabled>
      <textarea data-assistant-field="readonly_field" readonly>nope</textarea>
      <select data-assistant-field="disabled_select" disabled><option value="x">X</option></select>
    `
    const payload = useAssistantPageContextStore().collect(baseContext(), container)
    expect(payload.typed).toContainEqual({
      entity: 'pipeline:p1',
      field: 'environment',
      value: 'prod',
      provenance: 'user_typed',
    })
    expect(payload.typed).toContainEqual({
      entity: 'pipeline:p1',
      field: 'owner_name',
      value: 'Dana',
      provenance: 'user_typed',
    })
    expect(payload.typed.some(entry => entry.field === 'no-label')).toBe(true)
    expect(payload.typed.some(entry => entry.field === 'field_4')).toBe(true)
    expect(payload.typed.some(entry => entry.field === 'disabled_field')).toBe(false)
    expect(payload.typed.some(entry => entry.field === 'readonly_field')).toBe(false)
    expect(payload.typed.some(entry => entry.field === 'disabled_select')).toBe(false)
  })

  it('skips elements hidden by a computed display style', () => {
    const container = document.createElement('div')
    const input = document.createElement('input')
    input.setAttribute('data-assistant-field', 'computed_hidden')
    input.value = 'hidden'
    container.appendChild(input)
    const spy = vi.spyOn(window, 'getComputedStyle').mockImplementation((element) => {
      const display = element === input ? 'none' : 'block'
      return { display, visibility: 'visible', opacity: '1' } as CSSStyleDeclaration
    })
    try {
      const payload = useAssistantPageContextStore().collect(baseContext(), container)
      expect(payload.typed).toEqual([])
    } finally {
      spy.mockRestore()
    }
  })

  it('filters sensitive opt-in visible text and caps default headings at eight', () => {
    const container = document.createElement('div')
    container.innerHTML = `
      <span data-assistant-context="visible" data-assistant-field="status">Bearer leaked-token</span>
      <h2></h2>
      <h2>Bearer leaked-heading</h2>
      <h2>Heading 1</h2><h2>Heading 2</h2><h2>Heading 3</h2><h2>Heading 4</h2>
      <h2>Heading 5</h2><h2>Heading 6</h2><h2>Heading 7</h2><h2>Heading 8</h2>
      <h2>Heading 9</h2><h2>Heading 10</h2>
    `
    const payload = useAssistantPageContextStore().collect(baseContext(), container)
    expect(payload.visible).toHaveLength(8)
    expect(payload.visible.some(entry => entry.value.includes('leaked-token'))).toBe(false)
    expect(payload.visible.some(entry => entry.value.includes('leaked-heading'))).toBe(false)
  })

  it('drops stale entity registrations when the same route changes its referenced entities', () => {
    const store = useAssistantPageContextStore()
    store.setVisibleField('status', 'Running', { entity: 'pipeline:p1' })
    store.setDraftField('name', 'One', { entity: 'pipeline:p1' })
    store.setDraftField('name', 'Two', { entity: 'pipeline:p2' })
    const first = store.collect(baseContext({ entities: ['pipeline:p1', 'pipeline:p2'] }), null)
    expect(first.typed).toHaveLength(2)
    expect(first.visible).toHaveLength(1)

    const scoped = store.collect(baseContext({ entities: ['pipeline:p2'] }), null)
    expect(scoped.entities).toEqual(['pipeline:p2'])
    expect(scoped.typed).toEqual([
      { entity: 'pipeline:p2', field: 'name', value: 'Two', provenance: 'user_typed' },
    ])
    expect(scoped.visible).toEqual([])
  })

  it('keeps entity-less registrations when the entity scope changes', () => {
    const store = useAssistantPageContextStore()
    store.setVisibleField('page_status', 'Visible')
    store.setDraftField('page_note', 'Note')
    store.collect(baseContext({ entities: ['pipeline:p2'] }), null)
    const next = store.collect(baseContext({ entities: ['pipeline:p1', 'pipeline:p2'] }), null)
    expect(next.visible).toContainEqual({
      entity: 'pipeline:p1',
      field: 'page_status',
      value: 'Visible',
      provenance: 'browser_observed',
    })
    expect(next.typed).toContainEqual({
      entity: 'pipeline:p1',
      field: 'page_note',
      value: 'Note',
      provenance: 'user_typed',
    })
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
      { entity: 'pipeline:p1', field: 'name', value: 'New name', dirty: true },
      { entity: '', field: 'description', value: 'Details', dirty: false },
      { entity: '', field: 'visibility', value: 'team', dirty: false },
    ])

    const empty = collectOptInDomState(null)
    expect(empty.visible).toEqual([])
    expect(empty.drafts).toEqual([])
  })
})
