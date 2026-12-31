import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

describe('generated API schema', () => {
  it('documents the assistant append-message description', () => {
    const schema = readFileSync(resolve(__dirname, '../lib/api/schema.ts'), 'utf-8')
    expect(schema).toContain('Persist a transcript message only; it does not run a model turn.')
    expect(schema).toContain('Chat messages use ``POST /sessions/{id}/stream``')
  })
})
