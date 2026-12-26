import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  agentFormFields,
  buildAgentEditorFieldErrors,
  exampleFormFields,
  initialAgentForm,
  selectEditVersion,
  slugFieldError,
  slugify,
  templateIdFieldError,
  trimHyphens,
  versionFormFields,
} from '../lib/agentEditorForm'

const t = (key: string) => key

describe('agentEditorForm', () => {
  it('trims hyphens linearly and slugifies long hyphen runs', () => {
    expect(trimHyphens('---value---')).toBe('value')
    expect(trimHyphens('---')).toBe('')
    expect(trimHyphens('a-b')).toBe('a-b')
    expect(slugify('---Release   Notes---')).toBe('release-notes')
    expect(slugify(`${'-'.repeat(80)}name`)).toBe('name')
    expect(slugify(`${'a'.repeat(64)}-trailing`)).toHaveLength(64)
    expect(slugify(`${'-'.repeat(1000)}Name${'-'.repeat(1000)}`)).toBe('name')
  })

  it('slugify avoids backtracking hyphen-trim regexes', () => {
    const source = readFileSync(resolve('src/lib/agentEditorForm.ts'), 'utf8')
    expect(source).not.toContain('/^-+|-+$/g')
    expect(source).not.toContain('/-+$/')
  })

  it('validates the slug and template id fields', () => {
    expect(slugFieldError('Agent', 'valid-slug', t)).toBe('')
    expect(slugFieldError('Agent', 'a'.repeat(65), t)).toBe('views.AgentEditorView.slug_invalid')
    expect(slugFieldError('', '', t)).toBe('views.AgentEditorView.slug_invalid')
    expect(templateIdFieldError('', t)).toBe('')
    expect(templateIdFieldError('  ', t)).toBe('')
    expect(templateIdFieldError('not-a-uuid', t)).toBe('views.AgentEditorView.template_id_invalid')
    expect(templateIdFieldError('00000000-0000-0000-0000-000000000001', t)).toBe('')
  })

  it('builds empty field errors until submit and then validates every field', () => {
    const form = initialAgentForm()
    const empty = buildAgentEditorFieldErrors({ submitted: false, publishAttempted: false, isCreate: true, form, t })
    expect(empty.name).toBe('')
    expect(empty.slug).toBe('')

    const incomplete = { ...initialAgentForm(), harness: '' }
    const invalid = buildAgentEditorFieldErrors({ submitted: true, publishAttempted: true, isCreate: true, form: incomplete, t })
    expect(invalid.name).toBe('views.AgentEditorView.name_required')
    expect(invalid.description).toBe('views.AgentEditorView.description_required')
    expect(invalid.prompt_template).toBe('views.AgentEditorView.prompt_template_required')
    expect(invalid.model_backend_id).toBe('views.AgentEditorView.model_backend_required')
    expect(invalid.input_schema_id).toBe('views.AgentEditorView.input_schema_required')
    expect(invalid.output_schema_id).toBe('views.AgentEditorView.output_schema_required')
    expect(invalid.harness).toBe('views.AgentEditorView.harness_required')
    expect(invalid.model_class).toBe('views.AgentEditorView.model_class_required')

    const valid = buildAgentEditorFieldErrors({
      submitted: true,
      publishAttempted: true,
      isCreate: false,
      form: {
        ...initialAgentForm(),
        name: 'Agent',
        description: 'Does work',
        slug: 'agent',
        prompt_template: 'Prompt',
        model_backend_id: 'mb-1',
        input_schema_id: 'schema-1',
        output_schema_id: 'schema-1',
        harness: 'opencodev1',
        model_class: 'builder',
      },
      t,
    })
    expect(valid).toEqual({
      name: '',
      description: '',
      slug: '',
      prompt_template: '',
      model_backend_id: '',
      input_schema_id: '',
      output_schema_id: '',
      template_id: '',
      harness: '',
      model_class: '',
    })
  })

  it('selects the draft, then the current version, then falls back to the current id', () => {
    const draftSelection = selectEditVersion([
      { id: 'draft', version_no: 2, status: 'draft', kind: 'harness', parent_version_id: 'parent', parent_version_no: 1, parent_agent_name: 'Source' },
    ], 'current')
    expect(draftSelection.draftVersionId).toBe('draft')
    expect(draftSelection.appliedVersion?.id).toBe('draft')
    expect(draftSelection.parentVersionId).toBe('parent')
    expect(draftSelection.basedOnParentNo).toBe(1)
    expect(draftSelection.parentAgentName).toBe('Source')

    const currentSelection = selectEditVersion([
      { id: 'current', version_no: 3, status: 'published', kind: 'harness' },
    ], 'current')
    expect(currentSelection.draftVersionId).toBeNull()
    expect(currentSelection.appliedVersion?.id).toBe('current')
    expect(currentSelection.parentVersionId).toBe('current')
    expect(currentSelection.basedOnParentNo).toBe(3)
    expect(currentSelection.parentAgentName).toBeNull()

    const fallback = selectEditVersion([], 'missing')
    expect(fallback.draftVersionId).toBeNull()
    expect(fallback.appliedVersion).toBeNull()
    expect(fallback.parentVersionId).toBe('missing')
    expect(fallback.basedOnParentNo).toBeNull()
  })

  it('maps a loaded agent and a seeded example into form fields', () => {
    const defaults = agentFormFields({
      name: 'Agent',
      prompt_template: 'Prompt',
      is_executable: true,
    })
    expect(defaults).toEqual({
      name: 'Agent',
      description: '',
      slug: '',
      kind: 'inline_llm',
      prompt_template: 'Prompt',
      model_backend_id: undefined,
      input_schema_id: undefined,
      output_schema_id: undefined,
      template_id: '',
      required_environment_capabilities: '',
      agent_commands: '',
      is_executable: true,
    })
    const populated = agentFormFields({
      name: 'Harness',
      description: 'Does work',
      slug: 'harness',
      kind: 'harness',
      prompt_template: 'Prompt',
      model_backend_id: 'mb-1',
      input_schema_id: 'in-1',
      output_schema_id: 'out-1',
      template_id: 'tpl-1',
      required_environment_capabilities: ['docker', 'git'],
      agent_commands: ['npm test', 'ls'],
      is_executable: false,
    })
    expect(populated.required_environment_capabilities).toBe('docker, git')
    expect(populated.agent_commands).toBe('npm test\nls')
    expect(populated.kind).toBe('harness')

    const exampleDefaults = exampleFormFields({ id: 'ex-1', name: 'Example' })
    expect(exampleDefaults.kind).toBe('inline_llm')
    expect(exampleDefaults.slug).toBe('example')
    expect(exampleDefaults.model_backend_id).toBeUndefined()

    const harnessExample = exampleFormFields({
      id: 'ex-2',
      name: 'Harness Example',
      slug: 'custom-slug',
      description: 'Seeded',
      content_json: {
        kind: 'harness',
        prompt_template: 'Seeded prompt',
        harness: 'opencodev1',
        model_class: 'builder',
        required_environment_capabilities: ['docker', 42],
      },
    })
    expect(harnessExample.kind).toBe('harness')
    expect(harnessExample.slug).toBe('custom-slug')
    expect(harnessExample.prompt_template).toBe('Seeded prompt')
    expect(harnessExample.harness).toBe('opencodev1')
    expect(harnessExample.model_class).toBe('builder')
    expect(harnessExample.required_environment_capabilities).toBe('docker')
  })

  it('maps version fields into the form shape', () => {
    const fields = versionFormFields({ id: 'v1', version_no: 1, status: 'draft', kind: 'harness' })
    expect(fields).toEqual({
      kind: 'harness',
      harness: '',
      model_class: '',
      prompt_template: '',
      model_backend_id: undefined,
      input_schema_id: undefined,
      output_schema_id: undefined,
      required_environment_capabilities: '',
      agent_commands: '',
    })
    const populated = versionFormFields({
      id: 'v2',
      version_no: 2,
      status: 'draft',
      kind: 'harness',
      harness: 'opencodev1',
      model_class: 'builder',
      prompt_template: 'Do it',
      model_backend_id: 'mb-1',
      input_schema_id: 'schema-1',
      output_schema_id: 'schema-2',
      required_environment_capabilities: ['docker', 'git'],
      agent_commands: ['npm test', 'ls'],
    })
    expect(populated).toEqual({
      kind: 'harness',
      harness: 'opencodev1',
      model_class: 'builder',
      prompt_template: 'Do it',
      model_backend_id: 'mb-1',
      input_schema_id: 'schema-1',
      output_schema_id: 'schema-2',
      required_environment_capabilities: 'docker, git',
      agent_commands: 'npm test\nls',
    })
  })
})
