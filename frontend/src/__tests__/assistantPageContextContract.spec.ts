import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import fixture from './fixtures/assistantPageContextPayload.json'
import { useAssistantPageContextStore } from '../composables/usePageContextCollector'
import type { components } from '@/lib/api/schema'
import type { PageContext, PageContextDirtyEntry, PageContextValue } from '../types/assistant'

type SchemaPageContext = components['schemas']['AssistantPageContext']
type SchemaPageContextValue = NonNullable<SchemaPageContext['visible']>[number]
type SchemaPageContextDirtyEntry = NonNullable<SchemaPageContext['dirty']>[number]
const SCHEMA_SOURCE = readFileSync(resolve(__dirname, '../lib/api/schema.ts'), 'utf8')

type Expect<T extends true> = T
type Equal<A, B> = (<T>() => T extends A ? 1 : 2) extends (<T>() => T extends B ? 1 : 2) ? true : false

export type ContextKeysMatchGeneratedSchema = Expect<Equal<keyof PageContext, keyof SchemaPageContext>>
export type ValueKeysMatchGeneratedSchema = Expect<Equal<keyof PageContextValue, keyof SchemaPageContextValue>>
export type DirtyKeysMatchGeneratedSchema = Expect<Equal<keyof PageContextDirtyEntry, keyof SchemaPageContextDirtyEntry>>
export type ContextAssignableToGeneratedSchema = Expect<PageContext extends SchemaPageContext ? true : false>

describe('assistant page-context wire contract', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  function buildFixturePayload(): SchemaPageContext {
    const store = useAssistantPageContextStore()
    store.setVisibleField('pipeline.name', 'Deploy Pipeline')
    store.setVisibleField('pipeline.status', 'Running 2 of 5 nodes')
    store.setDraftField('name', 'Deploy Pipeline v2', { entity: 'pipeline:11111111-1111-1111-1111-111111111111' })
    const base: PageContext = {
      schema_version: 1,
      route: fixture.route,
      params: { ...fixture.params },
      entities: [...fixture.entities],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    const built: SchemaPageContext = store.collect(base, null)
    return built
  }

  it('collector output validates against the generated schema and matches the shared fixture', () => {
    const built = buildFixturePayload()
    const visible = built.visible ?? []
    const typed = built.typed ?? []
    const dirty = built.dirty ?? []
    expect(visible[0]).toBeDefined()
    expect(typed[0]).toBeDefined()
    expect(dirty[0]).toBeDefined()
    expect(built).toEqual(fixture)
    expect(Object.keys(built).sort()).toEqual(Object.keys(fixture).sort())
    expect(Object.keys(visible[0]).sort()).toEqual(Object.keys(fixture.visible[0]).sort())
    expect(Object.keys(typed[0]).sort()).toEqual(Object.keys(fixture.typed[0]).sort())
    expect(Object.keys(dirty[0]).sort()).toEqual(Object.keys(fixture.dirty[0]).sort())
  })

  it('collector output is accepted by the generated stream request body', () => {
    const built = buildFixturePayload()
    const streamBody: components['schemas']['StreamRequest'] = {
      content: 'hi',
      provider: 'openai',
      model: 'gpt-4o',
      page_context: built,
    }
    expect(streamBody.page_context?.route).toBe('pipeline-editor')
    expect(streamBody.page_context?.entities).toEqual(fixture.entities)
  })

  it('generated schema carries the append-message description from the backend docstring', () => {
    expect(SCHEMA_SOURCE).toContain('Persist a transcript message only; it does not run a model turn.')
    expect(SCHEMA_SOURCE).toContain('Chat messages use ``POST /sessions/{id}/stream``')
  })
})
