import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import type { VueWrapper } from '@vue/test-utils'
import ParameterPortForm from '../components/pipeline/composite/ParameterPortForm.vue'
import type { ParameterPort } from '../types/pipeline'

interface ParameterPortFormVm {
  localValue: unknown
}

function isParameterPortFormVm(value: object): value is ParameterPortFormVm {
  return 'localValue' in value
}

function formVm(wrapper: VueWrapper): ParameterPortFormVm {
  const vm: object = wrapper.vm
  if (!isParameterPortFormVm(vm)) {
    throw new Error('ParameterPortForm wrapper.vm is missing localValue')
  }
  return vm
}

function makePort(type: ParameterPort['type'], default_value?: unknown, multiline = false, options: ParameterPort['options'] = []): ParameterPort {
  return {
    id: 'p1',
    name: 'param',
    label: 'Param',
    type,
    required: false,
    default_value,
    multiline,
    options,
    target_injection: { mode: 'prompt_replace', node_id: '', injection_point: 'prompt_template' },
  }
}

describe('ParameterPortForm resolveDefaultFallback (SonarCloud coverage)', () => {
  it('falls back to false for boolean ports with no value', () => {
    const wrapper = mount(ParameterPortForm, {
      props: { port: makePort('boolean'), modelValue: undefined },
    })
    expect(formVm(wrapper).localValue).toBe(false)
  })

  it('falls back to 0 for number ports with no value', () => {
    const wrapper = mount(ParameterPortForm, {
      props: { port: makePort('number'), modelValue: undefined },
    })
    expect(formVm(wrapper).localValue).toBe(0)
  })

  it('falls back to empty string for string ports with no value', () => {
    const wrapper = mount(ParameterPortForm, {
      props: { port: makePort('string'), modelValue: undefined },
    })
    expect(formVm(wrapper).localValue).toBe('')
  })

  it('prefers an explicit default_value over the fallback', () => {
    const wrapper = mount(ParameterPortForm, {
      props: { port: makePort('string', 'preset'), modelValue: undefined },
    })
    expect(formVm(wrapper).localValue).toBe('preset')
  })

  it('emits changes for each control and renders reference placeholders', async () => {
    const stringWrapper = mount(ParameterPortForm, { props: { port: makePort('string'), modelValue: '' } })
    await stringWrapper.find('input').setValue('hello')
    expect(stringWrapper.emitted('update:modelValue')?.at(-1)).toEqual(['hello'])

    const numberWrapper = mount(ParameterPortForm, { props: { port: makePort('number'), modelValue: 0 } })
    await numberWrapper.find('input').setValue('4.5')
    expect(numberWrapper.emitted('update:modelValue')?.at(-1)).toEqual([4.5])

    const booleanWrapper = mount(ParameterPortForm, { props: { port: makePort('boolean'), modelValue: false } })
    const checkbox = booleanWrapper.find('input[type="checkbox"]')
    ;(checkbox.element as HTMLInputElement).checked = true
    await checkbox.trigger('change')
    expect(booleanWrapper.emitted('update:modelValue')?.at(-1)).toEqual([true])

    // The select-typed port renders the design-system AppSelect, so a choice is
    // an `update:modelValue` emit on the inner Select rather than a native
    // <select> change.
    const selectWrapper = mount(ParameterPortForm, { props: { port: makePort('select', undefined, false, [{ label: 'One', value: 'one' }]), modelValue: '' } })
    selectWrapper.findComponent({ name: 'Select' }).vm.$emit('update:modelValue', 'one')
    await selectWrapper.vm.$nextTick()
    expect(selectWrapper.emitted('update:modelValue')?.at(-1)).toEqual(['one'])

    const multilineWrapper = mount(ParameterPortForm, { props: { port: makePort('string', undefined, true), modelValue: '' } })
    await multilineWrapper.find('textarea').setValue('long text')
    expect(multilineWrapper.emitted('update:modelValue')?.at(-1)).toEqual(['long text'])

    expect(mount(ParameterPortForm, { props: { port: makePort('model_backend_ref'), modelValue: null } }).text()).toContain('Model backend picker')
    expect(mount(ParameterPortForm, { props: { port: makePort('schema_ref'), modelValue: null } }).text()).toContain('Schema picker')
  })

  it('labels a boolean port by its committed on or off state', () => {
    const enabled = mount(ParameterPortForm, { props: { port: makePort('boolean'), modelValue: true } })
    expect(enabled.text()).toContain('Enabled')

    const disabled = mount(ParameterPortForm, { props: { port: makePort('boolean'), modelValue: false } })
    expect(disabled.text()).toContain('Disabled')
  })

  it('falls back to the i18n label and an empty option list for a select port with neither', () => {
    // A select port can arrive with no label (use the placeholder copy) and no
    // options array (treat as empty). Both are the fallback arms of the AppSelect
    // bindings the native <select> used to cover implicitly.
    const port: ParameterPort = { ...makePort('select'), label: '', options: undefined }
    const wrapper = mount(ParameterPortForm, { props: { port, modelValue: '' } })
    const select = wrapper.findComponent({ name: 'Select' })
    expect(select.exists()).toBe(true)
    const options = select.props('options') as Array<{ value: string }>
    expect(options).toHaveLength(1)
  })

  it('renders the description hint when a non-string port provides one', () => {
    const port = { ...makePort('boolean'), description: 'Pick a value' }
    const wrapper = mount(ParameterPortForm, { props: { port, modelValue: false } })
    expect(wrapper.text()).toContain('Pick a value')
  })

  it('labels an enabled boolean port as "Enabled"', () => {
    const wrapper = mount(ParameterPortForm, { props: { port: makePort('boolean'), modelValue: true } })
    expect(wrapper.text()).toContain('Enabled')
  })
})
