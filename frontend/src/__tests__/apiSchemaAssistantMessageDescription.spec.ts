import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'
import { describe, expect, it } from 'vitest'

/**
 * Guards the generated OpenAPI schema against drifting away from the backend's
 * assistant append-message endpoint docstring. The schema is generated, so this
 * asserts the generator output actually carries the current description rather
 * than a stale one.
 */
describe('generated API schema', () => {
  it('documents the assistant append-message description', () => {
    const schemaPath = resolvePath(__dirname, '../lib/api/schema.ts')
    const schema = readFileSync(schemaPath, 'utf-8')
    expect(schema).toContain(
      '@description Persist a transcript message only; it does not run a model turn.'
    )
    expect(schema).toContain('Persist a transcript message only; it does not run a model turn.')
    expect(schema).toContain('Chat messages use ``POST /sessions/{id}/stream``')
  })
})
