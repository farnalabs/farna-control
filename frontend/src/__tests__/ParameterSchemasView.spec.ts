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

import { createI18n } from 'vue-i18n'
import AppSelect from '../components/shared/AppSelect.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import { api } from '../lib/api/client'
import enUS from '../locales/en-US.js'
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

// PrimeVue's TabList schedules a bare `setTimeout(updateInkBar, 150)` in
// mounted() and its beforeUnmount only unbinds the ink-bar/resize observers -
// the timer itself is never cancelled (primevue/tablist). Under the real clock
// that timer outlives this file: it fires after Vitest has torn the jsdom
// globals down and surfaces as an unhandled `ReferenceError: HTMLElement is not
// defined`, which fails the whole job even though every assertion passed.
//
// Faking ONLY the timeout pair puts it on a clock this file owns: setImmediate
// stays real, so `flush()`/`flushPromises()` keep resolving, while the afterEach
// drops every pending timer before the test can end. That is deterministic -
// the callback can never run once the test is over, regardless of machine speed
// or worker count - which a wall-clock wait would not be.
beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  vi.clearAllMocks()
  mockGet()
})

afterEach(() => {
  vi.clearAllTimers()
  vi.useRealTimers()
})

describe('ParameterSchemasView — list', () => {
  it('renders the loading state before data arrives', async () => {
    ;(api.GET as Mock).mockReturnValue(new Promise(() => {}))
    const wrapper = mountView()
    await flush()
    expect(wrapper.find('[data-testid="paramschema-new"]').exists()).toBe(true)
    // STATE-3: the list renders a pulse skeleton (TableSkeleton), not a spinner
    // and not a blank region. The placeholder table is the busy element; the
    // visually-hidden live region is its SIBLING (never inside a busy
    // ancestor, which would defer the announcement until it clears).
    const skeleton = wrapper.find('table[aria-busy="true"]')
    expect(skeleton.exists()).toBe(true)
    expect(skeleton.findAll('.animate-pulse').length).toBeGreaterThan(0)
    const status = wrapper.find('output[aria-live="polite"]')
    expect(status.exists()).toBe(true)
    expect(status.text()).toBe('Loading parameter schemas...')
    expect(status.element.closest('[aria-busy="true"]')).toBeNull()
    expect(wrapper.find('[data-testid="paramschema-delete"]').exists()).toBe(false)
  })

  it('renders the schema table with name, version and parameter count', async () => {
    const wrapper = await mountWithSchemas()
    const rows = wrapper.find('tbody').findAll('tr')
    expect(rows).toHaveLength(1)
    expect(wrapper.text()).toContain('Deployment Schema')
    expect(wrapper.text()).toContain('v3')
    expect(wrapper.text()).toContain('1')
  })

  it('shows the empty state when there are no schemas (fe-003)', async () => {
    const wrapper = await mountWithSchemas([])
    expect(wrapper.find('table').exists()).toBe(false)
    expect(wrapper.text()).toContain('No parameter schemas yet')
  })

  it('surfaces the list load failure inline (fe-002 message path)', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return { data: undefined, error: { detail: 'boom' } }
      return { data: { items: [] }, error: undefined }
    })
    const wrapper = mountView()
    await flush()
    expect(wrapper.text()).toContain('boom')
  })

  it('renders the ErrorAlert retry button by default (fe-002, FAR-608 fix)', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return { data: undefined, error: { detail: 'boom' } }
      return { data: { items: [] }, error: undefined }
    })
    const wrapper = mountView()
    await flush()
    expect(wrapper.text()).toContain('boom')
    expect(wrapper.findAll('button').filter((b) => b.text() === 'Retry')).toHaveLength(1)
  })
})

describe('ParameterSchemasView — editor', () => {
  it('opens the editor with the clicked schema pre-filled', async () => {
    const wrapper = await openEditor()

    expect(wrapper.find('[data-testid="paramschema-back"]').exists()).toBe(true)
    const nameInput = wrapper.find('[data-testid="paramschema-name-input"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('Deployment Schema')
    expect(wrapper.text()).toContain('v3')
    expect(wrapper.find('[data-testid="paramschema-param-0"]').exists()).toBe(true)
    expect((wrapper.find('[data-testid="paramschema-desc-input"]').element as HTMLTextAreaElement).value).toBe('Deployment parameters')
  })

  it('opens the editor for a schema via keyboard (Enter and Space) for a11y', async () => {
    const wrapper = await mountWithSchemas()
    const row = wrapper.find('tbody tr')
    expect(row.exists()).toBe(true)

    // Enter opens the editor for the focused schema row.
    await row.trigger('keydown', { key: 'Enter' })
    await flush()
    expect(wrapper.find('[data-testid="paramschema-name-input"]').exists()).toBe(true)

    // Back to the list, then Space re-opens the editor.
    await wrapper.find('[data-testid="paramschema-back"]').trigger('click')
    await flush()
    const row2 = wrapper.find('tbody tr')
    await row2.trigger('keydown', { key: ' ' })
    await flush()
    expect(wrapper.find('[data-testid="paramschema-name-input"]').exists()).toBe(true)
  })

  it('back button returns to the list', async () => {
    const wrapper = await openEditor()
    await wrapper.find('[data-testid="paramschema-back"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="paramschema-back"]').exists()).toBe(false)
    expect(wrapper.find('table').exists()).toBe(true)
  })

  it('the editor cancel button also returns to the list', async () => {
    const wrapper = await openEditor()
    await wrapper.findAll('button').find((b) => b.text() === 'Cancel')!.trigger('click')
    await flush()
    expect(wrapper.find('table').exists()).toBe(true)
  })

  it('save button is disabled while the name is empty', async () => {
    const wrapper = await openEditor()
    const vm = wrapper.vm as unknown as { schemaForm: { name: string } }
    vm.schemaForm.name = ''
    await flush()
    const saveBtn = wrapper.findAll('button').find((b) => b.text() === 'Save as New Version')
    expect(saveBtn?.attributes('disabled')).toBeDefined()
  })

  it('saves an edited schema as a new version via PUT and shows the success banner', async () => {
    ;(api.PUT as Mock).mockResolvedValue({
      data: schemaItem({ version: 4 }),
      error: undefined,
    })
    const wrapper = await openEditor()

    const saveBtn = wrapper.findAll('button').find((b) => b.text() === 'Save as New Version')
    expect(saveBtn?.attributes('disabled')).toBeUndefined()
    await saveBtn!.trigger('click')
    await flush()

    expect(api.PUT).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.PUT as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}')
    expect(opts.params.path.schema_id).toBe('ps-1')
    expect(opts.body.version).toBe(3)
    expect(opts.body.name).toBe('Deployment Schema')
    expect(opts.body.parameters[0].name).toBe('region')
    expect(opts.body.parameters[0].default_value).toBe('us-east-1')
    expect(wrapper.text()).toContain('Schema saved as new version.')
  })

  it('shows a save error when the PUT fails', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: undefined, error: { detail: 'name conflict' } })
    const wrapper = await openEditor()
    const saveBtn = wrapper.findAll('button').find((b) => b.text() === 'Save as New Version')
    await saveBtn!.trigger('click')
    await flush()
    expect(wrapper.text()).toContain('name conflict')
    expect(wrapper.text()).not.toContain('Schema saved as new version.')

    // FAR-1669 prove-the-fix: saveError must render through the SHARED
    // ErrorAlert — the pre-conversion bespoke div also showed the message
    // under the same markup, so findComponent is what fails on a revert.
    // Exactly one error surface, and it is non-retryable: the user fixes the
    // form and clicks Save again (an automatic Retry could double-create).
    const alerts = wrapper.findAllComponents(ErrorAlert)
    expect(alerts).toHaveLength(1)
    expect(alerts[0].props('retryable')).toBe(false)
    expect(alerts[0].text()).toContain('name conflict')
    expect(alerts[0].find('[data-testid="error-alert-retry"]').exists()).toBe(false)
  })

  it('creates a new schema via POST when no schema is being edited (new-schema path)', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: schemaItem({ id: 'ps-2', version: 1 }), error: undefined })
    const wrapper = await mountWithSchemas()
    const vm = wrapper.vm as unknown as {
      editingSchema: unknown
      schemaForm: { name: string; description: string; parameters: unknown[] }
      saveSchema: () => Promise<void>
    }
    vm.editingSchema = null
    vm.schemaForm = { name: 'Brand New', description: 'desc', parameters: [] }
    await vm.saveSchema()
    await flush()

    expect(api.POST).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.POST as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas')
    expect(opts.body.name).toBe('Brand New')
    expect(opts.body.description).toBe('desc')
    expect(opts.body.workspace_id).toBe('ws-default')
    expect((wrapper.vm as unknown as { saveSuccess: string }).saveSuccess).toBe('Schema created successfully.')
  })

  it('refuses to create a schema when the default workspace cannot be resolved', async () => {
    mockGet((url) => {
      if (url === '/api/v1/workspaces') return { data: undefined, error: { detail: 'workspace lookup failed' } }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      return { data: undefined, error: { detail: 'not found' } }
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      editingSchema: unknown
      saveError: string | null
      schemaForm: { name: string; description: string; parameters: unknown[] }
      saveSchema: () => Promise<void>
    }
    vm.editingSchema = null
    vm.schemaForm = { name: 'No Workspace', description: 'desc', parameters: [] }
    await vm.saveSchema()
    await flush()

    expect(api.POST).not.toHaveBeenCalled()
    expect(vm.saveError).toContain('Could not load workspaces to resolve the default workspace')
  })

  it('the New Schema button opens the editor with a blank form (FAR-608 fix)', async () => {
    // startNewSchema opens the editor via the creatingSchema flag instead of
    // setting editingSchema = null (which kept the list branch visible).
    const wrapper = await mountWithSchemas()
    await wrapper.find('[data-testid="paramschema-new"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="paramschema-back"]').exists()).toBe(true)
    expect(wrapper.find('table').exists()).toBe(false)
    const nameInput = wrapper.find('[data-testid="paramschema-name-input"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('')
    expect(api.POST).not.toHaveBeenCalled()
  })

  it('add parameter appends an editable parameter block', async () => {
    const wrapper = await openEditor()
    const addBtn = wrapper.findAll('button').find((b) => b.text().includes('Add Parameter'))
    expect(addBtn).toBeDefined()
    await addBtn!.trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="paramschema-param-1"]').exists()).toBe(true)
  })

  it('remove parameter deletes the block', async () => {
    const wrapper = await openEditor()
    await wrapper.find('[data-testid="paramschema-remove-param"]').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="paramschema-param-0"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('No parameters')
  })

  it('switching a parameter type to number reveals min/max inputs and clears stale fields', async () => {
    const wrapper = await openEditor()

    const vm = wrapper.vm as unknown as {
      schemaForm: { parameters: Array<Record<string, unknown>> }
    }
    vm.schemaForm.parameters[0].type = 'number'
    await flush()

    expect(wrapper.find('#paramschema-param-min-0').exists()).toBe(true)
    expect(wrapper.find('#paramschema-param-max-0').exists()).toBe(true)
    // onParamTypeChange cleared non-number fields
    expect(vm.schemaForm.parameters[0].options).toBeUndefined()

    vm.schemaForm.parameters[0].type = 'select'
    await flush()
    expect(wrapper.text()).toContain('Add option')

    vm.schemaForm.parameters[0].type = 'boolean'
    await flush()
    expect(vm.schemaForm.parameters[0].multiline).toBe(false)
  })

  it('a string parameter shows the multiline checkbox and a select parameter renders option editing', async () => {
    const wrapper = await openEditor()
    const vm = wrapper.vm as unknown as {
      schemaForm: { parameters: Array<Record<string, unknown>> }
    }

    // string: the parameter card renders two checkboxes — Required first,
    // then Multiline (only visible for string params). The seeded parameter
    // starts required, so toggle it OFF to exercise the v-model setter.
    const checkboxes = wrapper.findAll('input[type="checkbox"]')
    expect(checkboxes).toHaveLength(2)
    await checkboxes[0].setValue(false)
    expect(vm.schemaForm.parameters[0].required).toBe(false)
    await checkboxes[1].setValue(true)
    expect(vm.schemaForm.parameters[0].multiline).toBe(true)

    // select: add/remove option inputs
    vm.schemaForm.parameters[0].type = 'select'
    vm.schemaForm.parameters[0].options = ['a', 'b']
    await flush()
    const optionInputs = wrapper.findAll('input[placeholder="Option value"]')
    expect(optionInputs).toHaveLength(2)
    await wrapper.find('[data-testid="paramschema-remove-option"]').trigger('click')
    await flush()
    expect(wrapper.findAll('input[placeholder="Option value"]')).toHaveLength(1)
  })
})

describe('ParameterSchemasView — delete schema', () => {
  it('confirm box names the schema, DELETE succeeds and the list reloads', async () => {
    ;(api.DELETE as Mock).mockResolvedValue({ response: { status: 204, ok: true }, error: undefined })
    const wrapper = await mountWithSchemas()
    await wrapper.find('[data-testid="paramschema-delete"]').trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Delete "Deployment Schema"?')

    const confirmBtn = wrapper.findAll('button').find((b) => b.text() === 'Delete')
    await confirmBtn!.trigger('click')
    await flush()

    expect(api.DELETE).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.DELETE as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}')
    expect(opts.params.path.schema_id).toBe('ps-1')
    expect(wrapper.text()).not.toContain('Delete "Deployment Schema"?')
  })

  it('cancel closes the delete confirmation without deleting', async () => {
    const wrapper = await mountWithSchemas()
    await wrapper.find('[data-testid="paramschema-delete"]').trigger('click')
    await flush()
    await wrapper.findAll('button').find((b) => b.text() === 'Cancel')!.trigger('click')
    await flush()
    expect(wrapper.text()).not.toContain('Delete "Deployment Schema"?')
    expect(api.DELETE).not.toHaveBeenCalled()
  })

  it('409 conflict shows the referenced-by error message', async () => {
    ;(api.DELETE as Mock).mockResolvedValue({
      response: { status: 409 },
      error: { detail: 'conflict' },
    })
    const wrapper = await mountWithSchemas()
    await wrapper.find('[data-testid="paramschema-delete"]').trigger('click')
    await flush()
    const confirmBtn = wrapper.findAll('button').find((b) => b.text() === 'Delete')
    await confirmBtn!.trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Cannot delete: schema is referenced by Agent definitions or parameter sets.')
  })

  it('other delete failures surface the formatted error', async () => {
    ;(api.DELETE as Mock).mockResolvedValue({ response: { status: 500 }, error: { detail: 'db gone' } })
    const wrapper = await mountWithSchemas()
    await wrapper.find('[data-testid="paramschema-delete"]').trigger('click')
    await flush()
    await wrapper.findAll('button').find((b) => b.text() === 'Delete')!.trigger('click')
    await flush()
    expect(wrapper.text()).toContain('db gone')
    expect(wrapper.text()).not.toContain('Cannot delete: schema is referenced')
  })
})

describe('ParameterSchemasView — parameter sets tab', () => {
  it('keeps the description row visible with an em-dash fallback (STATE-6)', async () => {
    const wrapper = await openEditorAtSetsTab([
      setItem({ id: 'set-1', name: 'No Desc Values', description: null }),
      setItem({ id: 'set-2', name: 'Described Values', description: 'prod' }),
    ])
    expect(wrapper.text()).toContain('No Desc Values')
    expect(wrapper.text()).toContain('Described Values')
    // The empty description must still render its row (with '—'), not vanish.
    const emptyRow = wrapper.find('[data-testid="paramschema-set-set-1"]')
    expect(emptyRow.text()).toContain('—')
    expect(wrapper.find('[data-testid="paramschema-set-set-2"]').text()).toContain('prod')
  })

  it('renders a pulse skeleton while the sets tab is still loading', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return new Promise(() => {})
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
    // <output> may only contain phrasing content: it carries the status text
    // alone, and the skeleton blocks are a SIBLING busy region.
    const live = wrapper.find('output[aria-live="polite"]')
    expect(live.text()).toBe('Loading parameter sets...')
    expect(live.element.closest('[aria-busy="true"]')).toBeNull()
    const skeleton = wrapper.find('div[aria-busy="true"]')
    expect(skeleton.exists()).toBe(true)
    expect(skeleton.findAll('.animate-pulse').length).toBeGreaterThan(0)
    expect(wrapper.text()).not.toContain('No parameter sets yet.')
  })

  it('loads and lists parameter sets when the tab opens', async () => {
    const wrapper = await openEditorAtSetsTab()
    expect(api.GET).toHaveBeenCalledWith(
      '/api/v1/parameter-schemas/{schema_id}/sets',
      expect.objectContaining({ params: { path: { schema_id: 'ps-1' } } }),
    )
    expect(wrapper.text()).toContain('Prod Values')
    expect(wrapper.text()).toContain('prod')
    // FAR-2768: the sets list sits on the page surface under its own heading -
    // the set rows are the only cards, never nested inside an outer one.
    const setsHeading = wrapper.findAll('h2').find((h) => h.text() === 'Parameter Sets')
    expect(setsHeading).toBeDefined()
    expect(setsHeading!.element.closest('.card')).toBeNull()
    const setRow = wrapper.find('[data-testid="paramschema-set-set-1"]')
    expect(setRow.element.closest('.card')).toBeNull()
  })

  it('shows the empty message when no sets exist', async () => {
    const wrapper = await openEditorAtSetsTab([])
    expect(wrapper.text()).toContain('No parameter sets')
  })

  it('set load failure shows the error inline', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: undefined, error: { detail: 'sets down' } }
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
    expect(wrapper.text()).toContain('sets down')
  })

  it('creates a set via POST with the form values', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: setItem(), error: undefined })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()

    await wrapper.find('[data-testid="paramschema-set-name"]').setValue('Staging Values')
    await wrapper.find('#paramschema-set-value-region').setValue('us-west-2')
    await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
    await flush()

    expect(api.POST).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.POST as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/sets')
    expect(opts.params.path.schema_id).toBe('ps-1')
    expect(opts.body).toEqual({ name: 'Staging Values', description: null, values: { region: 'us-west-2' } })
    expect(wrapper.find('[data-testid="paramschema-set-name"]').exists()).toBe(false)
  })

  it('edit set pre-fills values and saves via PUT carrying the set version', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: setItem({ version: 3 }), error: undefined })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-edit-set"]').trigger('click')
    await flush()

    expect((wrapper.find('[data-testid="paramschema-set-name"]').element as HTMLInputElement).value).toBe('Prod Values')
    expect((wrapper.find('#paramschema-set-value-region').element as HTMLInputElement).value).toBe('eu-west-1')

    await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
    await flush()
    expect(api.PUT).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.PUT as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}')
    expect(opts.params.path.set_id).toBe('set-1')
    expect(opts.body.version).toBe(2)
  })

  it('set save failure keeps the form open with the error text', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: undefined, error: { detail: 'dup set' } })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()
    await wrapper.find('[data-testid="paramschema-set-name"]').setValue('Another')
    await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
    await flush()
    expect(wrapper.text()).toContain('dup set')
    expect(wrapper.find('[data-testid="paramschema-set-name"]').exists()).toBe(true)
  })

  it('clone set opens the form with the cloned name', async () => {
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-clone-set"]').trigger('click')
    await flush()
    const name = wrapper.find('[data-testid="paramschema-set-name"]')
    expect((name.element as HTMLInputElement).value).toBe('Prod Values (clone)')
  })

  it('delete set confirm box appears and DELETE removes it', async () => {
    ;(api.DELETE as Mock).mockResolvedValue({ response: { status: 204, ok: true }, error: undefined })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-delete-set"]').trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Delete set "Prod Values"?')

    const confirmBtn = wrapper.findAll('button').find((b) => b.text() === 'Delete')
    await confirmBtn!.trigger('click')
    await flush()
    expect(api.DELETE).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.DELETE as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}')
    expect(opts.params.path.set_id).toBe('set-1')
    expect(wrapper.text()).not.toContain('Delete set "Prod Values"?')
  })

  it('a failed set delete surfaces the error in the confirm block (FAR-608 fix)', async () => {
    // doDeleteSet used to only console.warn on failure; it now shows the
    // formatted error inline and keeps the confirmation open.
    ;(api.DELETE as Mock).mockResolvedValue({ response: { status: 500 }, error: { detail: 'nope' } })
    const wrapper = await openEditorAtSetsTab()
    await wrapper.find('[data-testid="paramschema-delete-set"]').trigger('click')
    await flush()
    await wrapper.findAll('button').find((b) => b.text() === 'Delete')!.trigger('click')
    await flush()
    expect(wrapper.text()).toContain('nope')
    expect(wrapper.text()).toContain('Prod Values')
  })

  it('model_backend_ref and schema_ref parameters render picker dropdowns with loaded options', async () => {
    const wrapper = await openEditorAtSetsTab([setItem({ values: {} })])
    // The value inputs live in the set editor — open it first.
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()
    ;(wrapper.vm as unknown as { schemaForm: { parameters: unknown[] } }).schemaForm.parameters = [
      { name: 'backend', label: 'Backend', type: 'model_backend_ref', required: false },
      { name: 'target', label: 'Target', type: 'schema_ref', required: false },
    ]
    await flush()
    const selects = wrapper.findAllComponents(AppSelect)
    const optionLabels = selects.flatMap((select) =>
      (select.props('options') as Array<{ label: string }>).map((option) => option.label),
    )
    expect(optionLabels).toContain('Stub Backend')
    expect(optionLabels).toContain('Deployment Schema')
  })

  it('binds every set-form picker type and falls back to short ids for nameless pickers', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: [setItem({ values: {} })], error: undefined }
      if (url === '/api/v1/parameter-schemas') return listPayload()
      // A nameless schema exercises the shortId fallback in schemaOptions.
      if (url === '/api/v1/schemas') return { data: { items: [{ id: 'sch-2' }], total: 1, page: 1, page_size: 100 }, error: undefined }
      // A nameless backend exercises the shortId fallback in modelBackendOptions.
      if (url === '/api/v1/model-backends') {
        return { data: { items: [{ id: 'mb-1', name: 'Stub Backend' }, { id: 'mb-2' }] }, error: undefined }
      }
      return { data: undefined, error: { detail: 'not found' } }
    })
    const wrapper = mountView()
    await flush()
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    await switchTab(wrapper, 'Parameter Sets')
    await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
    await flush()
    ;(wrapper.vm as unknown as { schemaForm: { parameters: unknown[] } }).schemaForm.parameters = [
      { name: 'flag', label: 'Flag', type: 'boolean', required: false },
      { name: 'choice', label: 'Choice', type: 'select', required: false, options: ['a', 'b'] },
      // A select with no options covers the `param.options || []` fallback.
      { name: 'loose', label: 'Loose', type: 'select', required: false },
      { name: 'backend', label: 'Backend', type: 'model_backend_ref', required: false },
      { name: 'target', label: 'Target', type: 'schema_ref', required: false },
    ]
    await flush()

    const selectFor = (id: string) => {
      const match = wrapper
        .findAllComponents(AppSelect)
        .find((select) => select.find(`[data-testid="paramschema-set-value-${id}"]`).exists())
      expect(match, `set-form select for ${id}`).toBeDefined()
      return match!
    }

    await selectFor('flag').vm.$emit('update:modelValue', true)
    await selectFor('choice').vm.$emit('update:modelValue', 'b')
    await selectFor('loose').vm.$emit('update:modelValue', 'anything')
    await selectFor('backend').vm.$emit('update:modelValue', 'mb-2')
    await selectFor('target').vm.$emit('update:modelValue', 'sch-2')
    await flush()

    const vm = wrapper.vm as unknown as { setForm: { values: Record<string, unknown> } }
    expect(vm.setForm.values.flag).toBe(true)
    expect(vm.setForm.values.choice).toBe('b')
    expect(vm.setForm.values.loose).toBe('anything')
    expect(vm.setForm.values.backend).toBe('mb-2')
    expect(vm.setForm.values.target).toBe('sch-2')

    const labelsFor = (id: string) =>
      (selectFor(id).props('options') as Array<{ label: string }>).map((option) => option.label)
    expect(labelsFor('backend')).toContain('Stub Backend')
    expect(labelsFor('backend')).toContain('#mb-2')
    expect(labelsFor('target')).toContain('#sch-2')
  })
})

describe('ParameterSchemasView — references tab', () => {
  async function openEditorAtRefsTab(references: unknown) {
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

  it('renders a pulse skeleton while the references tab is still loading', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/references') return new Promise(() => {})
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
    // <output> may only contain phrasing content: it carries the status text
    // alone, and the skeleton blocks are a SIBLING busy region.
    const live = wrapper.find('output[aria-live="polite"]')
    expect(live.text()).toBe('Loading schema references...')
    expect(live.element.closest('[aria-busy="true"]')).toBeNull()
    const skeleton = wrapper.find('div[aria-busy="true"]')
    expect(skeleton.exists()).toBe(true)
    expect(skeleton.findAll('.animate-pulse').length).toBeGreaterThan(0)
    expect(wrapper.text()).not.toContain('Agent definitions using this schema')
  })

  it('lists agents and sets that reference the schema', async () => {
    const wrapper = await openEditorAtRefsTab({
      agents: [{ id: 'agent-1', name: 'Deployer Agent' }],
      sets: [{ id: 'set-1', name: 'Prod Values' }],
    })
    expect(api.GET).toHaveBeenCalledWith(
      '/api/v1/parameter-schemas/{schema_id}/references',
      expect.objectContaining({ params: { path: { schema_id: 'ps-1' } } }),
    )
    expect(wrapper.text()).toContain('Agent definitions using this schema')
    expect(wrapper.text()).toContain('Deployer Agent')
    expect(wrapper.text()).toContain('Prod Values')
    // No agent-detail route is registered, so the reference is text rather
    // than a link: /admin/agents/:id used to hit the catch-all redirect and
    // silently send the operator to the dashboard.
    expect(wrapper.find('a[href="/admin/agents/agent-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="paramschema-ref-agent-agent-1"]').text()).toBe('Deployer Agent')
  })

  it('shows (0) counts when nothing references the schema', async () => {
    const wrapper = await openEditorAtRefsTab({ agents: [], sets: [] })
    expect(wrapper.text()).toContain('(0)')
  })

  it('the references error alert renders a retry button (fe-002, FAR-608 fix)', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/references') return { data: undefined, error: { detail: 'refs down' } }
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
    expect(wrapper.text()).toContain('refs down')
    expect(wrapper.findAll('button').filter((b) => b.text() === 'Retry')).toHaveLength(1)
  })
})

describe('ParameterSchemasView — validate tab', () => {
  async function openEditorAtValidateTab() {
    const wrapper = await openEditor()
    await switchTab(wrapper, 'Validate')
    return wrapper
  }

  // The tab also renders a button labelled "Validate"; the action button is
  // the LAST match in DOM order (TabList renders before TabPanels).
  function validateButton(wrapper: Awaited<ReturnType<typeof openEditor>>) {
    const matches = wrapper.findAll('button').filter((b) => b.text() === 'Validate')
    return matches[matches.length - 1]
  }

  it('validates values via POST and shows the success banner', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: { valid: true }, error: undefined })
    const wrapper = await openEditorAtValidateTab()

    await wrapper.find('#paramschema-validate-value-region').setValue('ap-south-1')
    await validateButton(wrapper).trigger('click')
    await flush()

    expect(api.POST).toHaveBeenCalledTimes(1)
    const [url, opts] = (api.POST as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/validate')
    expect(opts.params.path.schema_id).toBe('ps-1')
    expect(opts.body).toEqual({ values: { region: 'ap-south-1' } })
    expect(wrapper.text()).toContain('Validation passed')
  })

  it('a 2xx response with valid:false is treated as a failed validation (FAR-608 fix)', async () => {
    // doValidate honours the response body's valid flag: a 200 body of
    // { valid: false, errors: [...] } renders the failed-validation state.
    ;(api.POST as Mock).mockResolvedValue({
      data: { valid: false, errors: [{ field: 'region', message: 'unknown region' }] },
      error: undefined,
    })
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed:')
    expect(wrapper.text()).not.toContain('Validation passed')
    expect(wrapper.text()).toContain('region')
  })

  it('an error envelope with an array detail lists the failing fields', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: undefined, error: { detail: [{ field: 'region', message: 'required' }] } })
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed:')
    // Each entry renders `e.field || e.message` — the field name wins.
    expect(wrapper.text()).toContain('region')
  })

  it('a thrown validation error is surfaced as a message entry', async () => {
    ;(api.POST as Mock).mockRejectedValue(new Error('validator offline'))
    const wrapper = await openEditorAtValidateTab()
    await validateButton(wrapper).trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed:')
    expect(wrapper.text()).toContain('validator offline')
  })

  it('binds boolean and select inputs in the validate tab', async () => {
    const wrapper = await openEditorAtValidateTab()
    ;(wrapper.vm as unknown as { schemaForm: { parameters: unknown[] } }).schemaForm.parameters = [
      { name: 'flag', label: 'Flag', type: 'boolean', required: false },
      { name: 'choice', label: 'Choice', type: 'select', required: false, options: ['a', 'b'] },
      // A select with no options covers the `param.options || []` fallback.
      { name: 'loose', label: 'Loose', type: 'select', required: false },
    ]
    await flush()

    const selectFor = (id: string) => {
      const match = wrapper
        .findAllComponents(AppSelect)
        .find((select) => select.find(`[data-testid="paramschema-validate-value-${id}"]`).exists())
      expect(match, `validate-tab select for ${id}`).toBeDefined()
      return match!
    }

    await selectFor('flag').vm.$emit('update:modelValue', true)
    await selectFor('choice').vm.$emit('update:modelValue', 'a')
    await selectFor('loose').vm.$emit('update:modelValue', 'anything')
    await flush()

    const vm = wrapper.vm as unknown as { validateValues: Record<string, unknown> }
    expect(vm.validateValues.flag).toBe(true)
    expect(vm.validateValues.choice).toBe('a')
    expect(vm.validateValues.loose).toBe('anything')
  })

  it('opens the editor for a schema row via keyboard (Enter / Space) for a11y (FAR-821)', async () => {
    const wrapper = await mountWithSchemas()
    const row = wrapper.find('tbody tr')
    expect(row.exists()).toBe(true)

    await row.trigger('keydown', { key: 'Enter' })
    await flush()
    expect(wrapper.find('[data-testid="paramschema-name-input"]').exists()).toBe(true)

    // Close and reopen with Space to cover both keydown handlers.
    await wrapper.find('[data-testid="paramschema-back"]').trigger('click')
    await flush()
    await wrapper.find('tbody tr').trigger('keydown', { key: ' ', code: 'Space' })
    await flush()
    expect(wrapper.find('[data-testid="paramschema-name-input"]').exists()).toBe(true)
  })
})

describe('ParameterSchemasView — picker preload', () => {
  it('loads model backends and schemas on mount for the ref pickers', async () => {
    await mountWithSchemas()
    const urls = (api.GET as Mock).mock.calls.map((c: unknown[]) => c[0])
    expect(urls).toContain('/api/v1/model-backends')
    expect(urls).toContain('/api/v1/schemas')
  })

  it('walks every model-backends page for the picker options', async () => {
    const firstPage = Array.from({ length: 100 }, (_, i) => ({ id: `mb-${i}`, name: `Backend ${i}` }))
    mockGet((url, opts) => {
      const page = (opts as { params?: { query?: { page?: number } } } | undefined)?.params?.query?.page ?? 1
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/model-backends') {
        return page === 1
          ? { data: { items: firstPage, total: 101 }, error: undefined }
          : { data: { items: [{ id: 'mb-100', name: 'Backend 100' }], total: 101 }, error: undefined }
      }
      if (url === '/api/v1/schemas') return listPayload()
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { modelBackends: unknown[] }
    expect(vm.modelBackends).toHaveLength(101)
  })

  it('still loads the schemas picker when the model-backends read fails', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: undefined, error: { detail: 'backends down' } }
      if (url === '/api/v1/schemas') return listPayload()
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { modelBackends: unknown[]; allSchemas: unknown[] }
    expect(vm.modelBackends).toHaveLength(0)
    expect(vm.allSchemas).toHaveLength(1)
    warn.mockRestore()
  })

  it('still loads the model-backends picker when the schemas read rejects', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: { items: [{ id: 'mb-1', name: 'Stub Backend' }] }, error: undefined }
      if (url === '/api/v1/schemas') return Promise.reject(new Error('schemas down'))
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { modelBackends: unknown[]; allSchemas: unknown[] }
    expect(vm.modelBackends).toHaveLength(1)
    expect(vm.allSchemas).toHaveLength(0)
    warn.mockRestore()
  })
})

describe('ParameterSchemasView — a11y accessible names (FAR-366)', () => {
  it('gives the schema and parameter editor inputs an aria-label', async () => {
    const wrapper = await openEditor()
    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
    const expected: Record<string, string> = {
      'paramschema-name-input': i18n.global.t('views.ParameterSchemasView.name'),
      'paramschema-param-name-0': i18n.global.t('views.ParameterSchemasView.param_name'),
      'paramschema-param-label-0': i18n.global.t('views.ParameterSchemasView.param_label'),
      'paramschema-param-desc-0': i18n.global.t('views.ParameterSchemasView.param_desc'),
    }
    for (const [testid, label] of Object.entries(expected)) {
      const control = wrapper.find(`[data-testid="${testid}"]`)
      expect(control.exists(), testid).toBe(true)
      expect(control.attributes('aria-label'), testid).toBe(label)
    }
  })
})

// Guards the mechanism above rather than one instance of the bug: this mounts a
// real PrimeVue TabList and asserts its ink-bar timer really lands on the fake
// clock, and that unmounting alone would not cancel it. If a PrimeVue upgrade
// stops scheduling that timer (or starts clearing it on unmount) this fails, so
// the guard is retired deliberately instead of silently rotting.
describe('ParameterSchemasView — tab timer hygiene', () => {
  it('keeps the TabList ink-bar timer on the fake clock so no timer can outlive the file', async () => {
    const wrapper = await openEditor()
    expect(wrapper.find('[role="tablist"]').exists()).toBe(true)
    expect(vi.getTimerCount()).toBeGreaterThan(0)

    wrapper.unmount()
    // beforeUnmount only unbinds the ink-bar/resize observers, so an unmount
    // leaves the timer pending - clearing it is the only reliable stop.
    expect(vi.getTimerCount()).toBeGreaterThan(0)

    vi.clearAllTimers()
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('ParameterSchemasView — defensive payload edges', () => {
  it('opens a schema whose parameters payload is absent with no parameter blocks', async () => {
    // editSchema reads `(schema.parameters || [])`; a schema that omits the
    // field must open with zero parameter blocks rather than throwing.
    const wrapper = await mountWithSchemas([schemaItem({ parameters: undefined })])
    await wrapper.find('tbody tr').trigger('click')
    await flush()
    expect(wrapper.find('[data-testid="paramschema-param-0"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('No parameters')
  })

  it('treats a missing sets payload as an empty set list', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: undefined, error: undefined }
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
    expect(wrapper.text()).toContain('No parameter sets')
  })

  it('falls back to set version 1 when the edited set is no longer in the list', async () => {
    ;(api.PUT as Mock).mockResolvedValue({ data: setItem({ version: 1 }), error: undefined })
    const wrapper = await openEditorAtSetsTab()
    const vm = wrapper.vm as unknown as {
      editingSet: boolean
      editingSetId: string | null
      setForm: { name: string; description?: string; values: Record<string, unknown> }
      saveSet: () => Promise<void>
    }
    vm.editingSet = true
    vm.editingSetId = 'ghost-set'
    vm.setForm = { name: 'Ghost', description: '', values: {} }
    await vm.saveSet()
    await flush()
    expect(api.PUT).toHaveBeenCalledTimes(1)
    const [, opts] = (api.PUT as Mock).mock.calls[0]
    expect(opts.body.version).toBe(1)
  })

  it('treats a 2xx validation body with valid:false and no errors as an empty error list', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: { valid: false }, error: undefined })
    const wrapper = await openEditor()
    await switchTab(wrapper, 'Validate')
    const validateButtons = wrapper.findAll('button').filter((b) => b.text() === 'Validate')
    await validateButtons[validateButtons.length - 1].trigger('click')
    await flush()
    expect(wrapper.text()).toContain('Validation failed:')
    expect(wrapper.findAll('li')).toHaveLength(0)
  })

  it('renders an error entry that has neither field nor message by falling back to the entry itself', async () => {
    ;(api.POST as Mock).mockResolvedValue({ data: undefined, error: { detail: [{}] } })
    const wrapper = await openEditor()
    await switchTab(wrapper, 'Validate')
    const validateButtons = wrapper.findAll('button').filter((b) => b.text() === 'Validate')
    await validateButtons[validateButtons.length - 1].trigger('click')
    await flush()
    const items = wrapper.findAll('li')
    expect(items).toHaveLength(1)
    // Vue renders an object with no field/message as its JSON-ish display.
    expect(items[0].text()).toBe('{}')
  })

  it('treats picker payloads that omit items as empty option lists', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: {}, error: undefined }
      if (url === '/api/v1/schemas') return { data: {}, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { modelBackends: unknown[]; allSchemas: unknown[] }
    expect(vm.modelBackends).toHaveLength(0)
    expect(vm.allSchemas).toHaveLength(0)
  })

  it('skips the picker assignment when the picker response carries no data envelope', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: undefined, error: undefined }
      if (url === '/api/v1/schemas') return { data: undefined, error: undefined }
      return { data: undefined, error: { detail: 'x' } }
    })
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as { modelBackends: unknown[]; allSchemas: unknown[] }
    expect(vm.modelBackends).toHaveLength(0)
    expect(vm.allSchemas).toHaveLength(0)
  })

  it('logs a warning and keeps the picker lists empty when the lookups resolve error envelopes', async () => {
    mockGet((url) => {
      if (url === '/api/v1/parameter-schemas') return listPayload()
      if (url === '/api/v1/model-backends') return { data: undefined, error: { detail: 'backends rejected' } }
      if (url === '/api/v1/schemas') return { data: undefined, error: { detail: 'schemas rejected' } }
      return { data: undefined, error: { detail: 'x' } }
    })
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      const wrapper = mountView()
      await flush()
      const vm = wrapper.vm as unknown as { modelBackends: unknown[]; allSchemas: unknown[] }
      expect(vm.modelBackends).toHaveLength(0)
      expect(vm.allSchemas).toHaveLength(0)
      expect(warn).toHaveBeenCalledWith('Failed to load model backend picker options', 'backends rejected')
      expect(warn).toHaveBeenCalledWith('Failed to load schema picker options', 'schemas rejected')
    } finally {
      warn.mockRestore()
    }
  })
})
