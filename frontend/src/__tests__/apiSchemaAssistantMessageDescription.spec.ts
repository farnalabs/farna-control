import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'
import { describe, expect, it } from 'vitest'

describe('generated API schema', () => {
  it('documents the assistant append-message description', () => {
    const schemaPath = resolvePath(__dirname, '../lib/api/schema.ts')
    const schema = readFileSync(schemaPath, 'utf-8')
    expect(schema).toContain(
      '@description Persist a transcript message only; it does not run a model turn.'
    )
  })
})
