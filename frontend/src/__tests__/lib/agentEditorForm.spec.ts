import { describe, expect, it } from 'vitest'
import { MAX_SLUG_LENGTH, exampleFormFields, slugify } from '../../lib/agentEditorForm'

describe('slugify', () => {
  it('lowercases, hyphenates and trims separators', () => {
    expect(slugify('  My Agent!!  ')).toBe('my-agent')
    expect(slugify('---Already--Settled---')).toBe('already-settled')
  })

  it('trims long leading and trailing hyphen runs without super-linear backtracking', () => {
    const longRun = '-'.repeat(5000)
    expect(slugify(`${longRun}agent${longRun}`)).toBe('agent')
  })

  it('drops a trailing hyphen cut by the length limit', () => {
    const name = `${'a'.repeat(MAX_SLUG_LENGTH - 1)} b`
    const slug = slugify(name)
    expect(slug.length).toBeLessThanOrEqual(MAX_SLUG_LENGTH)
    expect(slug.endsWith('-')).toBe(false)
    expect(slug).toBe('a'.repeat(MAX_SLUG_LENGTH - 1))
  })
})

describe('exampleFormFields', () => {
  it('builds inline defaults from an example without content', () => {
    const fields = exampleFormFields({ id: 'lib-1', name: 'Seeded Agent' })
    expect(fields).toEqual({
      name: 'Seeded Agent',
      description: '',
      slug: 'seeded-agent',
      kind: 'inline_llm',
      harness: 'opencodev1',
      model_class: '',
      prompt_template: '',
      model_backend_id: undefined,
      input_schema_id: undefined,
      output_schema_id: undefined,
      template_id: '',
      required_environment_capabilities: '',
      agent_commands: '',
      is_executable: true,
    })
  })

  it('maps harness content, slug, description and string capabilities', () => {
    const fields = exampleFormFields({
      id: 'lib-2',
      name: 'Harness Example',
      description: 'Seeded harness',
      slug: 'custom-slug',
      content_json: {
        kind: 'harness',
        prompt_template: 'Seeded prompt',
        harness: 'opencodev1',
        model_class: 'builder',
        required_environment_capabilities: ['docker', 3],
      },
    })
    expect(fields.slug).toBe('custom-slug')
    expect(fields.description).toBe('Seeded harness')
    expect(fields.kind).toBe('harness')
    expect(fields.prompt_template).toBe('Seeded prompt')
    expect(fields.harness).toBe('opencodev1')
    expect(fields.model_class).toBe('builder')
    expect(fields.required_environment_capabilities).toBe('docker')
    expect(fields.agent_commands).toBe('')
  })
})
