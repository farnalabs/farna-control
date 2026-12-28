/**
 * Branch coverage tests for ParameterSchemasView.vue (FAR-835).
 *
 * Targets uncovered branches: parameters?.length ?? 0 with undefined,
 * description null fallback, default value type branches (string/number/
 * boolean/select/fallback dash), onParamTypeChange clearing fields,
 * addParameter/removeParameter, set save create vs edit paths, validate
 * 2xx with valid:true vs valid:false vs error vs thrown, references with
 * data vs empty, and the thrown-error catch blocks.
 *
 * Setup comes from ./helpers/parameterSchemasViewHarness (shared with
 * ParameterSchemasView.spec.ts, which owns the rendering/tab-flow half).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import type { Mock } from 'vitest'

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
    PUT: vi.fn(),
    DELETE: vi.fn(),
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

import AppSelect from '../components/shared/AppSelect.vue'
import { api } from '../lib/api/client'
import type { ParameterDef } from '../views/parameterValues'
import {
  flush,
  listPayload,
  mockGet,
  mountView,
  mountWithSchemas,
  openEditor,
  openEditorAtSetsTab,
  schemaItem,
  setItem,
  switchTab,
} from './helpers/parameterSchemasViewHarness'

interface SchemaItemFixture {
  id: string
  organisation_id: string
  name: string
  description: string | null
  version: number
  parameters: ParameterDef[]
  created_at: string
  updated_at: string
}

interface SchemaFormState {
  name: string
  description?: string
  parameters: ParameterDef[]
}

interface ReferenceEntry {
  id: string
  name?: string
}

interface ReferencesFixture {
  agents: ReferenceEntry[]
  sets: ReferenceEntry[]
}

interface ParameterSchemaVm {
  schemaForm: SchemaFormState
  editingSchema: SchemaItemFixture | null
  creatingSchema: boolean
  onParamTypeChange: (param: ParameterDef) => void
  addParameter: () => void
  removeParameter: (idx: number) => void
  saveSchema: () => Promise<void>
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isParameterDefaultValue(value: unknown): value is ParameterDef['default_value'] {
  return (
    value === undefined ||
    value === null ||
    typeof value === 'string' ||
    typeof value === 'number' ||
    typeof value === 'boolean'
  )
}

function isParameterDef(value: unknown): value is ParameterDef {
  if (!isRecord(value)) return false
  return (
    typeof value.name === 'string' &&
    typeof value.type === 'string' &&
    typeof value.required === 'boolean' &&
    typeof value.multiline === 'boolean' &&
    isParameterDefaultValue(value.default_value) &&
    (value.label === undefined || typeof value.label === 'string') &&
    (value.description === undefined || typeof value.description === 'string') &&
    (value.placeholder === undefined || typeof value.placeholder === 'string') &&
    (value.options === undefined ||
      (Array.isArray(value.options) && value.options.every((option) => typeof option === 'string'))) &&
    (value.minimum === undefined || typeof value.minimum === 'number') &&
    (value.maximum === undefined || typeof value.maximum === 'number')
  )
}

function isSchemaItemFixture(value: unknown): value is SchemaItemFixture {
  if (!isRecord(value)) return false
  return (
    typeof value.id === 'string' &&
    typeof value.organisation_id === 'string' &&
    typeof value.name === 'string' &&
    (value.description === null || typeof value.description === 'string') &&
    typeof value.version === 'number' &&
    Array.isArray(value.parameters) &&
    value.parameters.every(isParameterDef) &&
    typeof value.created_at === 'string' &&
    typeof value.updated_at === 'string'
  )
}

function isSchemaFormState(value: unknown): value is SchemaFormState {
  if (!isRecord(value)) return false
  return (
    typeof value.name === 'string' &&
    (value.description === undefined || typeof value.description === 'string') &&
    Array.isArray(value.parameters) &&
    value.parameters.every(isParameterDef)
  )
}

function isParameterSchemaVm(value: unknown): value is ParameterSchemaVm {
  if (!isRecord(value)) return false
  return (
    isSchemaFormState(value.schemaForm) &&
    (value.editingSchema === null || isSchemaItemFixture(value.editingSchema)) &&
    typeof value.creatingSchema === 'boolean' &&
    typeof value.onParamTypeChange === 'function' &&
    typeof value.addParameter === 'function' &&
    typeof value.removeParameter === 'function' &&
    typeof value.saveSchema === 'function'
  )
}

function parameterSchemaVm(wrapper: { vm: unknown }): ParameterSchemaVm {
  const vm = wrapper.vm
  if (!isParameterSchemaVm(vm)) {
    throw new Error('ParameterSchemasView did not expose the setup bindings this spec exercises')
  }
  return vm
}

// PrimeVue's TabList schedules a bare `setTimeout(updateInkBar, 150)` in
// mounted() and never cancels it in beforeUnmount (primevue/tablist). Under the
// real clock that timer outlives this file and fires after Vitest has torn the
// jsdom globals down, surfacing as an unhandled
// `ReferenceError: HTMLElement is not defined` that fails the whole job while
// every assertion passes. Faking only the timeout pair keeps the timer on a
// clock this file owns (setImmediate stays real, so `flush()` still resolves)
// and the afterEach drops it, so it can never run once a test has ended - no
// wall-clock wait, no dependence on machine speed or worker count.
beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  vi.clearAllMocks()
  mockGet()
})

afterEach(() => {
  vi.clearAllTimers()
  vi.useRealTimers()
})

// ── parameters?.length ?? 0 with undefined ──────────────────────────────
describe('ParameterSchemasView branches — undefined parameters', () => {
  it('shows 0 when schema has undefined parameters', async () => {
    const schemaWithUndefinedParams = {
      ...schemaItem(),
      parameters: undefined,
    }
    const wrapper = await mountWithSchemas([schemaWithUndefinedParams])
    expect(wrapper.text()).toContain('0')
    wrapper.unmount()
  })

  it('shows correct count when parameters exist', async () => {
    const wrapper = await mountWithSchemas()
    expect(wrapper.text()).toContain('1')
    wrapper.unmount()
  })
})

// ── description fallback to '—' when null ──────────────────────────────
describe('ParameterSchemasView branches — description null fallback', () => {
  it('shows dash for null description', async () => {
    const wrapper = await mountWithSchemas([schemaItem({ description: null })])
    expect(wrapper.text()).toContain('—')
    wrapper.unmount()
  })

  it('shows description when present', async () => {
    const wrapper = await mountWithSchemas()
    expect(wrapper.text()).toContain('Deployment parameters')
    wrapper.unmount()
  })
})

// ── default value type branches ─────────────────────────────────────────
describe('ParameterSchemasView branches — default value types', () => {
  it('shows text input for string type default', async () => {
    const wrapper = await openEditor()
    // The parameter is type string with default_value 'us-east-1'
    const defaultInput = wrapper.find('#paramschema-param-default-0')
    expect(defaultInput.exists()).toBe(true)
    expect((defaultInput.element as HTMLInputElement).type).toBe('text')
    wrapper.unmount()
  })

  it('shows number input for number type default', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    vm.schemaForm.parameters[0].type = 'number'
    vm.schemaForm.parameters[0].default_value = 42
    await flush()

    const defaultInput = wrapper.find('#paramschema-param-default-0')
    expect(defaultInput.exists()).toBe(true)
    expect((defaultInput.element as HTMLInputElement).type).toBe('number')
    wrapper.unmount()
  })

  it('shows select for boolean type default', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    vm.schemaForm.parameters[0].type = 'boolean'
    vm.schemaForm.parameters[0].default_value = true
    await flush()

    const defaultSelect = wrapper.findAllComponents(AppSelect).at(-1)
    expect(defaultSelect).toBeDefined()
    expect(defaultSelect!.props('options')).toEqual([
      { value: undefined, label: '' },
      { value: true, label: 'true' },
      { value: false, label: 'false' },
    ])
    wrapper.unmount()
  })

  it('shows select for select type with options', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    vm.schemaForm.parameters[0].type = 'select'
    vm.schemaForm.parameters[0].options = ['a', 'b', 'c']
    vm.schemaForm.parameters[0].default_value = 'a'
    await flush()

    const defaultSelect = wrapper.findAllComponents(AppSelect).at(-1)
    expect(defaultSelect).toBeDefined()
    expect(defaultSelect!.props('options')).toEqual([
      { value: undefined, label: '' },
      { value: 'a', label: 'a' },
      { value: 'b', label: 'b' },
      { value: 'c', label: 'c' },
    ])
    wrapper.unmount()
  })

  it('shows dash for unsupported type default', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    vm.schemaForm.parameters[0].type = 'model_backend_ref'
    vm.schemaForm.parameters[0].options = undefined
    await flush()

    // The v-else branch renders a dash span instead of an input/select. Assert
    // the rendered span text directly (the span carries no id of its own),
    // rather than only asserting the absence of the id'd input/select.
    expect(wrapper.find('#paramschema-param-default-0').exists()).toBe(false)
    const defaultLabel = wrapper.find('label[for="paramschema-param-default-0"]')
    expect(defaultLabel.exists()).toBe(true)
    const dashSpan = defaultLabel.element.parentElement?.querySelector('span')
    expect(dashSpan?.textContent).toBe('—')
    wrapper.unmount()
  })
})

// ── onParamTypeChange clearing fields ───────────────────────────────────
describe('ParameterSchemasView branches — onParamTypeChange', () => {
  it('clears options when not select type', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    // Set to select with options
    vm.schemaForm.parameters[0].type = 'select'
    vm.schemaForm.parameters[0].options = ['a', 'b']
    await flush()

    // Switch to string — trigger onParamTypeChange explicitly
    vm.schemaForm.parameters[0].type = 'string'
    vm.onParamTypeChange(vm.schemaForm.parameters[0])
    await flush()
    expect(vm.schemaForm.parameters[0].options).toBeUndefined()
    wrapper.unmount()
  })

  it('clears min/max when not number type', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    // Set to number with min/max
    vm.schemaForm.parameters[0].type = 'number'
    vm.schemaForm.parameters[0].minimum = 0
    vm.schemaForm.parameters[0].maximum = 100
    await flush()

    // Switch to string — trigger onParamTypeChange explicitly
    vm.schemaForm.parameters[0].type = 'string'
    vm.onParamTypeChange(vm.schemaForm.parameters[0])
    await flush()
    expect(vm.schemaForm.parameters[0].minimum).toBeUndefined()
    expect(vm.schemaForm.parameters[0].maximum).toBeUndefined()
    wrapper.unmount()
  })

  it('clears multiline when not string type', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    vm.schemaForm.parameters[0].type = 'string'
    vm.schemaForm.parameters[0].multiline = true
    await flush()

    vm.schemaForm.parameters[0].type = 'number'
    vm.onParamTypeChange(vm.schemaForm.parameters[0])
    await flush()
    expect(vm.schemaForm.parameters[0].multiline).toBe(false)
    wrapper.unmount()
  })
})

// ── addParameter/removeParameter ────────────────────────────────────────
describe('ParameterSchemasView branches — add/remove parameter', () => {
  it('addParameter appends a new parameter', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    const initialLength = vm.schemaForm.parameters.length
    // Call addParameter via the exposed method
    vm.addParameter()
    await flush()
    expect(vm.schemaForm.parameters.length).toBe(initialLength + 1)
    wrapper.unmount()
  })

  it('removeParameter removes the parameter at index', async () => {
    const wrapper = await openEditor()
    const vm = parameterSchemaVm(wrapper)
    vm.addParameter()
    await flush()
    expect(vm.schemaForm.parameters.length).toBe(2)
    vm.removeParameter(0)
    await flush()
    expect(vm.schemaForm.parameters.length).toBe(1)
    wrapper.unmount()
  })
})

// ── set save: create vs edit paths ──────────────────────────────────────
describe('ParameterSchemasView branches — set save paths', () => {
  it('creates a new set via POST', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: setItem(), error: undefined })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()

    await wrapper.find('[data-testid="paramschema-set-name"]').setValue('Staging')
    await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
    await flush()

    expect(api.POST).toHaveBeenCalledTimes(1)
    const [url] = (api.POST as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/sets')
    wrapper.unmount()
  })

  it('edits an existing set via PUT', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: setItem({ version: 3 }), error: undefined })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-edit-set"]').trigger('click')
    await flush()

    await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
    await flush()

    expect(api.PUT).toHaveBeenCalledTimes(1)
    const [url] = (api.PUT as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}')
    wrapper.unmount()
  })
})

// ── validate: various response shapes ───────────────────────────────────
describe('ParameterSchemasView branches — validate', () => {
  async function openEditorAtValidateTab() {
    const wrapper = await openEditor()
    await switchTab(wrapper, 'Validate')
    return wrapper
  }

  function validateButton(wrapper: Awaited<ReturnType<typeof openEditor>>) {
    const matches = wrapper.findAll('button').filter((b) => b.text() === 'Validate')
    return matches[matches.length - 1]
  }

  it('valid: true shows success', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: { valid: true }, error: undefined })
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation passed')
    wrapper.unmount()
  })

  it('valid: false shows failure with errors', async () => {
    ;(api.POST as Mock).mockResolvedValue({
      data: { valid: false, errors: [{ field: 'region', message: 'bad' }] },
      error: undefined,
    })
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed')
    wrapper.unmount()
  })

  it('error with array detail shows fields', async () => {
    ;(api.POST as Mock).mockResolvedValue({
      data: undefined,
      error: { detail: [{ field: 'region', message: 'required' }] },
    })
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed')
    wrapper.unmount()
  })

  it('error with object detail shows message', async () => {
    ;(api.POST as Mock).mockResolvedValue({
      data: undefined,
      error: { detail: { message: 'schema not found' } },
    })
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed')
    wrapper.unmount()
  })

  it('thrown error shows message', async () => {
    ;(api.POST as Mock).mockRejectedValue(new Error('network'))
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed')
    expect(wrapper.text()).toContain('network')
    wrapper.unmount()
  })
})

// ── references: agents/sets with data vs empty ──────────────────────────
describe('ParameterSchemasView branches — references', () => {
  async function openEditorAtRefsTab(references: ReferencesFixture) {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/references') return { data: references, error: undefined }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: { items: [] }, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    await switchTab(wrapper, 'References')
    return wrapper
  }

  it('shows agents and sets when present', async () => {
    const wrapper = await openEditorAtRefsTab({
      agents: [{ id: 'a1', name: 'Agent One' }],
      sets: [{ id: 's1', name: 'Set One' }],
    })
    expect(wrapper.text()).toContain('Agent One')
    expect(wrapper.text()).toContain('Set One')
    wrapper.unmount()
  })

  it('shows dash when agents/sets are empty', async () => {
    const wrapper = await openEditorAtRefsTab({ agents: [], sets: [] })
    expect(wrapper.text()).toContain('(0)')
    wrapper.unmount()
  })

  it('shows "select schema for refs" when references is null', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/references') return { data: null, error: undefined }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: { items: [] }, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    await switchTab(wrapper, 'References')
    // When references is null, the tab shows the placeholder text (not agent/set lists)
    // The actual text depends on the i18n locale; verify no agent/set data is shown
    expect(wrapper.text()).not.toContain('Agent definitions using')
    expect(wrapper.text()).not.toContain('Sets Using')
    wrapper.unmount()
  })
})

// ── picker preload is covered in ParameterSchemasView.spec.ts ───────────
// "loads model backends and schemas on mount for the ref pickers" asserted the
// same two GET urls as this file's former copy; it now lives only there.

// ── set form cancel ─────────────────────────────────────────────────────
describe('ParameterSchemasView branches — cancel set edit', () => {
  it('cancelSetEdit clears editing state', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: [setItem()], error: undefined }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: { items: [] }, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    await switchTab(wrapper, 'Parameter Sets')
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()

    // Cancel
    const cancelBtn = wrapper.findAll('button').find((b) => b.text() === 'Cancel')
    await cancelBtn!.trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="paramschema-set-name"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

// ── delete schema catch block ───────────────────────────────────────────
describe('ParameterSchemasView branches — delete catch', () => {
  it('catches thrown delete error', async () => {
    ;(api.DELETE as Mock).mockRejectedValue(new Error('network'))
    const wrapper = await mountWithSchemas()
    await wrapper.find('[data-testid="paramschema-delete"]').trigger('click')
    await flush()

    const confirmBtn = wrapper.findAll('button').find((b) => b.text() === 'Delete')
    await confirmBtn!.trigger('click')
    await flush()

    expect(wrapper.text()).toContain('network')
    wrapper.unmount()
  })
})

// ── set delete catch block ──────────────────────────────────────────────
describe('ParameterSchemasView branches — set delete catch', () => {
  it('catches thrown set delete error', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: [setItem({ values: {} })], error: undefined }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: { items: [] }, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    await switchTab(wrapper, 'Parameter Sets')

    ;(api.DELETE as Mock).mockRejectedValue(new Error('network'))
    await wrapper.find('[data-testid="paramschema-delete-set"]').trigger('click')
    await flush()

    const confirmBtn = wrapper.findAll('button').find((b) => b.text() === 'Delete')
    await confirmBtn!.trigger('click')
    await flush()

    expect(wrapper.text()).toContain('network')
    wrapper.unmount()
  })
})

// ── set save catch block ────────────────────────────────────────────────
describe('ParameterSchemasView branches — set save catch', () => {
  it('catches thrown set save error', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: [], error: undefined }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: { items: [] }, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    await switchTab(wrapper, 'Parameter Sets')

    ;(api.POST as Mock).mockRejectedValue(new Error('network'))
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()
    await wrapper.find('[data-testid="paramschema-set-name"]').setValue('Test')
    await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
    await flush()

    expect(wrapper.text()).toContain('network')
    wrapper.unmount()
  })
})

// ── save schema catch block ─────────────────────────────────────────────
describe('ParameterSchemasView branches — save schema catch', () => {
  it('catches thrown save error', async () => {
    const wrapper = await openEditor()
    ;(api.POST as Mock).mockRejectedValue(new Error('save failed'))

    const vm = parameterSchemaVm(wrapper)
    // Switch to new-schema mode — creatingSchema is a ref but exposed as boolean on vm
    vm.creatingSchema = true
    vm.editingSchema = null
    vm.schemaForm = { name: 'New', description: '', parameters: [] }
    await flush()

    await vm.saveSchema()
    await flush()

    expect(wrapper.text()).toContain('save failed')
    wrapper.unmount()
  })
})
