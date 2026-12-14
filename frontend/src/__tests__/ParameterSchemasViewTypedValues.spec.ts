/**
 * Typed parameter-value accessors for ParameterSchemasView (FAR-3175).
 *
 * The view stores a parameter default, a set value and a validation value in
 * one union-typed slot (`string | number | boolean | null`). Each control is
 * bound through an accessor that narrows to the kind its `param.type` branch
 * proves, and writes the runtime type back unchanged. These cases drive the
 * real controls and assert the value the view sends on the wire, so a control
 * that silently coerced a number to a string (or accepted a boolean in a text
 * slot) would fail here.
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
import {
  flush,
  listPayload,
  mockGet,
  mountView,
  schemaItem,
  setItem,
  switchTab,
} from './helpers/parameterSchemasViewHarness'

// PrimeVue's TabList schedules a bare `setTimeout(updateInkBar, 150)` in
// mounted() and never cancels it in beforeUnmount (primevue/tablist). Faking
// only the timeout pair keeps that timer on a clock this file owns, so it can
// never fire once the test has torn jsdom down (see the sibling specs).
beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  vi.clearAllMocks()
  ;(api.PUT as Mock).mockResolvedValue({ data: schemaItem({ version: 4 }), error: undefined })
  ;(api.POST as Mock).mockResolvedValue({ data: setItem(), error: undefined })
})

afterEach(() => {
  vi.clearAllTimers()
  vi.useRealTimers()
})

/** One parameter of each editor branch, so every control is reachable. */
const TYPED_PARAMS = [
  { name: 'text', label: 'Text', type: 'string', required: false, multiline: false, default_value: 'us-east-1' },
  { name: 'notes', label: 'Notes', type: 'string', required: false, multiline: true },
  { name: 'count', label: 'Count', type: 'number', required: false },
  { name: 'flag', label: 'Flag', type: 'boolean', required: false },
  { name: 'choice', label: 'Choice', type: 'select', required: false, options: ['a', 'b'] },
]

type MountedView = ReturnType<typeof mountView>

function mockTypedSchema(parameters: unknown[], sets: unknown[] = []) {
  mockGet((url) => {
    if (url === '/api/v1/parameter-schemas') return listPayload([schemaItem({ parameters })])
    if (url === '/api/v1/parameter-schemas/{schema_id}/sets') return { data: sets, error: undefined }
    if (url === '/api/v1/schemas') return listPayload()
    if (url === '/api/v1/model-backends') return { data: { items: [] }, error: undefined }
    return { data: undefined, error: { detail: 'not found' } }
  })
}

/** Opens the schema editor on the Schema (default) tab. */
async function openTypedEditor(parameters: unknown[] = TYPED_PARAMS, sets: unknown[] = []) {
  mockTypedSchema(parameters, sets)
  const wrapper = mountView()
  await flush()
  await wrapper.find('tbody tr').trigger('click')
  await flush()
  return wrapper
}

/** Opens the new-set form (Parameter Sets tab) for the typed schema. */
async function openTypedSetForm(parameters: unknown[] = TYPED_PARAMS) {
  const wrapper = await openTypedEditor(parameters)
  await switchTab(wrapper, 'Parameter Sets')
  await wrapper.find('[data-testid="paramschema-new-set"]').trigger('click')
  await flush()
  return wrapper
}

/** Save the open schema and return the parameters the view sent. */
async function savedParameters(wrapper: MountedView) {
  await wrapper.find('[data-testid="paramschema-save"]').trigger('click')
  await flush()
  expect(api.PUT, 'the edited schema is saved with PUT').toHaveBeenCalledTimes(1)
  const [, options] = (api.PUT as Mock).mock.calls[0]
  const body = options.body as { parameters: Array<{ default_value?: unknown }> }
  return body.parameters
}

/** Save the open set (named here) and return the values the view sent. */
async function savedSetValues(wrapper: MountedView) {
  await wrapper.find('[data-testid="paramschema-set-name"]').setValue('Typed Values')
  await wrapper.find('[data-testid="paramschema-set-save"]').trigger('click')
  await flush()
  expect(api.POST, 'a new set is created with POST').toHaveBeenCalledTimes(1)
  const [, options] = (api.POST as Mock).mock.calls[0]
  const body = options.body as { values: Record<string, unknown> }
  return body.values
}

/** The AppSelect that owns the control with `testid`. */
function selectFor(wrapper: MountedView, testid: string) {
  const match = wrapper
    .findAllComponents(AppSelect)
    .find((select) => select.find(`[data-testid="${testid}"]`).exists())
  expect(match, `select for ${testid}`).toBeDefined()
  return match!
}

describe('ParameterSchemasView typed values - default value editor', () => {
  it('writes a string default through the typed accessor', async () => {
    const wrapper = await openTypedEditor()
    await wrapper.find('#paramschema-param-default-0').setValue('eu-west-1')
    await flush()
    const parameters = await savedParameters(wrapper)
    expect(parameters[0].default_value).toBe('eu-west-1')
    wrapper.unmount()
  })

  it('writes a number default as a number, not a string', async () => {
    const wrapper = await openTypedEditor()
    await wrapper.find('#paramschema-param-default-2').setValue('7')
    await flush()
    const parameters = await savedParameters(wrapper)
    expect(parameters[2].default_value).toBe(7)
    wrapper.unmount()
  })

  it('writes a boolean default from the boolean select', async () => {
    const wrapper = await openTypedEditor()
    await selectFor(wrapper, 'paramschema-param-default-3').vm.$emit('update:modelValue', true)
    await flush()
    const parameters = await savedParameters(wrapper)
    expect(parameters[3].default_value).toBe(true)
    wrapper.unmount()
  })

  it('writes a select default from the option select', async () => {
    const wrapper = await openTypedEditor()
    await selectFor(wrapper, 'paramschema-param-default-4').vm.$emit('update:modelValue', 'b')
    await flush()
    const parameters = await savedParameters(wrapper)
    expect(parameters[4].default_value).toBe('b')
    wrapper.unmount()
  })

  it('renders a boolean default as empty in a text control', async () => {
    // A boolean cannot legitimately sit in a string slot; the accessor is what
    // guarantees one never reaches the text control (it reads back as empty).
    const wrapper = await openTypedEditor([{ ...TYPED_PARAMS[0], default_value: true }])
    const input = wrapper.find('#paramschema-param-default-0')
    expect(input.exists()).toBe(true)
    expect((input.element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('renders an unset default as empty in a text control', async () => {
    const wrapper = await openTypedEditor([{ ...TYPED_PARAMS[0], default_value: undefined }])
    const input = wrapper.find('#paramschema-param-default-0')
    expect(input.exists()).toBe(true)
    expect((input.element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('drops a non-storable value emitted by a default select', async () => {
    const wrapper = await openTypedEditor()
    await selectFor(wrapper, 'paramschema-param-default-3').vm.$emit('update:modelValue', {
      not: 'a parameter value',
    })
    await flush()
    const parameters = await savedParameters(wrapper)
    // The boolean default stays unset, which the save path renders as null.
    expect(parameters[3].default_value).toBeNull()
    wrapper.unmount()
  })
})

describe('ParameterSchemasView typed values - set form controls', () => {
  it('stores a string set value', async () => {
    const wrapper = await openTypedSetForm()
    await wrapper.find('[data-testid="paramschema-set-value-text"]').setValue('eu-west-1')
    await flush()
    expect((await savedSetValues(wrapper)).text).toBe('eu-west-1')
    wrapper.unmount()
  })

  it('stores and re-renders a multiline set value from the textarea', async () => {
    const wrapper = await openTypedSetForm()
    const textarea = wrapper.find('[data-testid="paramschema-set-value-notes"]')
    await textarea.setValue('first line\nsecond line')
    await flush()
    // The getter feeds the stored value back into the same textarea.
    expect((textarea.element as HTMLTextAreaElement).value).toBe('first line\nsecond line')
    expect((await savedSetValues(wrapper)).notes).toBe('first line\nsecond line')
    wrapper.unmount()
  })

  it('stores a number set value as a number and re-renders it', async () => {
    const wrapper = await openTypedSetForm()
    const numberInput = wrapper.find('[data-testid="paramschema-set-value-count"]')
    await numberInput.setValue('42')
    await flush()
    expect((numberInput.element as HTMLInputElement).value).toBe('42')
    expect((await savedSetValues(wrapper)).count).toBe(42)
    wrapper.unmount()
  })

  it('stores a boolean set value', async () => {
    const wrapper = await openTypedSetForm()
    await selectFor(wrapper, 'paramschema-set-value-flag').vm.$emit('update:modelValue', false)
    await flush()
    expect((await savedSetValues(wrapper)).flag).toBe(false)
    wrapper.unmount()
  })

  it('stores a select set value', async () => {
    const wrapper = await openTypedSetForm()
    await selectFor(wrapper, 'paramschema-set-value-choice').vm.$emit('update:modelValue', 'a')
    await flush()
    expect((await savedSetValues(wrapper)).choice).toBe('a')
    wrapper.unmount()
  })

  it('keeps an explicitly cleared select value as an unset entry', async () => {
    const wrapper = await openTypedSetForm()
    await selectFor(wrapper, 'paramschema-set-value-choice').vm.$emit('update:modelValue', undefined)
    await flush()
    const values = await savedSetValues(wrapper)
    // The blank option is the "unset" sentinel: the key is written as
    // undefined so a cleared choice overrides an inherited value.
    expect('choice' in values).toBe(true)
    expect(values.choice).toBeUndefined()
    wrapper.unmount()
  })

  it('drops a non-storable value emitted by a set select', async () => {
    const wrapper = await openTypedSetForm()
    await selectFor(wrapper, 'paramschema-set-value-choice').vm.$emit('update:modelValue', ['not', 'storable'])
    await flush()
    expect('choice' in (await savedSetValues(wrapper))).toBe(false)
    wrapper.unmount()
  })
})

describe('ParameterSchemasView typed values - validate form controls', () => {
  it('stores validate textarea, number and select values', async () => {
    const wrapper = await openTypedEditor()
    await switchTab(wrapper, 'Validate')

    await wrapper.find('[data-testid="paramschema-validate-value-notes"]').setValue('checked by hand')
    await flush()
    await wrapper.find('[data-testid="paramschema-validate-value-count"]').setValue('3')
    await flush()
    await selectFor(wrapper, 'paramschema-validate-value-choice').vm.$emit('update:modelValue', 'b')
    await flush()

    const validateButton = wrapper.findAll('button').filter((button) => button.text() === 'Validate').at(-1)
    expect(validateButton, 'the validate button').toBeDefined()
    await validateButton!.trigger('click')
    await flush()

    expect(api.POST).toHaveBeenCalledTimes(1)
    const [url, options] = (api.POST as Mock).mock.calls[0]
    expect(url).toBe('/api/v1/parameter-schemas/{schema_id}/validate')
    const body = options.body as { values: Record<string, unknown> }
    expect(body.values.notes).toBe('checked by hand')
    expect(body.values.count).toBe(3)
    expect(body.values.choice).toBe('b')
    wrapper.unmount()
  })
})

describe('ParameterSchemasView typed values - stored map narrowing', () => {
  it('narrows a cloned set map and drops non-storable entries', async () => {
    const wrapper = await openTypedEditor(TYPED_PARAMS, [
      setItem({
        description: '',
        values: { text: 'kept', count: 5, flag: true, blank: null, dropped: { nested: true } },
      }),
    ])
    await switchTab(wrapper, 'Parameter Sets')
    await wrapper.find('[data-testid="paramschema-clone-set"]').trigger('click')
    await flush()

    const values = await savedSetValues(wrapper)
    expect(values).toEqual({ text: 'kept', count: 5, flag: true, blank: null })
    wrapper.unmount()
  })

  it('narrows an edited set map with an empty description', async () => {
    const wrapper = await openTypedEditor(TYPED_PARAMS, [
      setItem({ description: '', values: { text: 'edited', dropped: { nested: true } } }),
    ])
    await switchTab(wrapper, 'Parameter Sets')
    await wrapper.find('[data-testid="paramschema-edit-set"]').trigger('click')
    await flush()

    const nameField = wrapper.find('[data-testid="paramschema-set-name"]')
    expect(nameField.exists()).toBe(true)
    expect((nameField.element as HTMLInputElement).value).toBe('Prod Values')
    expect((wrapper.find('[data-testid="paramschema-set-value-text"]').element as HTMLInputElement).value).toBe('edited')
    wrapper.unmount()
  })

  it('tolerates a null values map when cloning a set', async () => {
    const wrapper = await openTypedEditor(TYPED_PARAMS, [setItem({ values: null })])
    await switchTab(wrapper, 'Parameter Sets')
    await wrapper.find('[data-testid="paramschema-clone-set"]').trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="paramschema-set-name"]').exists()).toBe(true)
    expect((await savedSetValues(wrapper))).toEqual({})
    wrapper.unmount()
  })
})

describe('ParameterSchemasView typed values - text input handler guard', () => {
  it('ignores a text input event whose target is not a form control', async () => {
    const wrapper = await openTypedSetForm()
    const textarea = wrapper.find('[data-testid="paramschema-set-value-notes"]')
    // A textarea always dispatches with itself as the target, so drive the
    // defensive arm directly: an event whose target is not an element must not
    // throw and must not write.
    const event = new Event('input')
    Object.defineProperty(event, 'target', { value: document.createTextNode('x') })
    ;(textarea.element as HTMLTextAreaElement).dispatchEvent(event)
    await flush()

    expect('notes' in (await savedSetValues(wrapper))).toBe(false)
    wrapper.unmount()
  })
})
