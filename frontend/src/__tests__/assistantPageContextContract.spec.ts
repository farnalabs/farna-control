import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import fixture from './fixtures/assistantPageContextPayload.json'
import { useAssistantPageContextStore } from '../composables/usePageContextCollector'
import type { components } from '@/lib/api/schema'

type SchemaPageContext = components['schemas']['AssistantPageContext']

const SCHEMA_KEYS: Array<keyof SchemaPageContext> = [
  'schema_version',
  'route',
  'params',
  'entities',
  'visible',
  'typed',
  'dirty',
  'truncated',
]

describe('assistant page-context wire contract', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('fixture keys match the generated backend schema keys', () => {
    expect(Object.keys(fixture).sort()).toEqual([...SCHEMA_KEYS].sort())
  })

  it('fixture shape is assignable to the generated schema and stream request body', () => {
    const payload = fixture as unknown as SchemaPageContext
    const streamBody: components['schemas']['StreamRequest'] = {
      content: 'hi',
      provider: 'openai',
      model: 'gpt-4o',
      page_context: payload,
    }
    expect(streamBody.page_context?.route).toBe('pipeline-editor')

    const entryKeys: Array<keyof NonNullable<SchemaPageContext['visible']>[number]> = ['field', 'value', 'provenance']
    expect(Object.keys(fixture.visible[0]).sort()).toEqual([...entryKeys].sort())

    const dirtyKeys: Array<keyof NonNullable<SchemaPageContext['dirty']>[number]> = ['entity', 'field', 'value']
    expect(Object.keys(fixture.dirty[0]).sort()).toEqual([...dirtyKeys].sort())
  })

  it('collector builder output matches the shared fixture exactly', () => {
    const store = useAssistantPageContextStore()
    store.setVisibleField('pipeline.name', 'Deploy Pipeline')
    store.setVisibleField('pipeline.status', 'Running 2 of 5 nodes')
    store.setDraftField('name', 'Deploy Pipeline v2', { entity: 'pipeline:11111111-1111-1111-1111-111111111111' })
    const base = {
      schema_version: 1,
      route: fixture.route,
      params: fixture.params,
      entities: fixture.entities,
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    const built = store.collect(base, null)
    expect(built).toEqual(fixture)
  })
})
