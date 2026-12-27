import { describe, it, expect, vi } from 'vitest'
import { mount } from '@vue/test-utils'

vi.mock('../composables/useApi', () => ({
  useApi: () => ({
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  }),
}))

import PortDefinitionPanel from '../components/pipeline/composite/PortDefinitionPanel.vue'
import type { ParameterPort, ParameterPortType } from '../types/pipeline'

// Shape of PortDefinitionPanel's `<script setup>` form state, mirrored here so the
// spec exercises the component through a checked setup interface instead of a cast.
interface PortFormState {
  name: string
  label: string
  description: string
  type: ParameterPortType
  required: boolean
  default: string
  multiline: boolean
}

interface PortDefinitionPanelSetup {
  form: PortFormState
  savePort: () => void
}

const PORT_FORM_KEYS: readonly (keyof PortFormState)[] = [
  'name',
  'label',
  'description',
  'type',
  'required',
  'default',
  'multiline',
]

function isPortFormState(value: object): value is PortFormState {
  return PORT_FORM_KEYS.every((key) => key in value)
}

function isPortDefinitionPanelSetup(vm: object): vm is PortDefinitionPanelSetup {
  if (!('form' in vm) || !('savePort' in vm)) return false
  const form = vm.form
  if (typeof form !== 'object' || form === null) return false
  return isPortFormState(form) && typeof vm.savePort === 'function'
}

function mountPanel() {
  return mount(PortDefinitionPanel, {
    props: { ports: [], nodeIds: [], nodes: [] },
  })
}

type PanelWrapper = ReturnType<typeof mountPanel>

function setupOf(wrapper: PanelWrapper): PortDefinitionPanelSetup {
  const vm = wrapper.vm
  if (!isPortDefinitionPanelSetup(vm)) {
    throw new Error('PortDefinitionPanel did not expose the form and savePort setup bindings')
  }
  return vm
}

function lastPort(wrapper: PanelWrapper): ParameterPort {
  const emitted = wrapper.emitted<[ParameterPort[]]>('update:ports')
  if (!emitted || emitted.length === 0) {
    throw new Error('PortDefinitionPanel did not emit update:ports')
  }
  const ports = emitted[emitted.length - 1][0]
  if (ports.length === 0) {
    throw new Error('PortDefinitionPanel emitted an empty port list')
  }
  return ports[ports.length - 1]
}

describe('PortDefinitionPanel savePort default_value branches (SonarCloud coverage)', () => {
  it('leaves default_value undefined when the default is empty', async () => {
    const wrapper = mountPanel()
    const vm = setupOf(wrapper)
    vm.form.name = 'eport'
    vm.form.label = 'E Port'
    vm.form.type = 'string'
    vm.form.default = ''
    vm.savePort()
    expect(lastPort(wrapper).default_value).toBeUndefined()
  })

  it('coerces to a number when type is number', async () => {
    const wrapper = mountPanel()
    const vm = setupOf(wrapper)
    vm.form.name = 'nport'
    vm.form.label = 'N Port'
    vm.form.type = 'number'
    vm.form.default = '42'
    vm.savePort()
    expect(lastPort(wrapper).default_value).toBe(42)
  })

  it('sets boolean default_value when type is boolean', async () => {
    const wrapper = mountPanel()
    const vm = setupOf(wrapper)
    vm.form.name = 'bport'
    vm.form.label = 'B Port'
    vm.form.type = 'boolean'
    vm.form.default = 'true'
    vm.savePort()
    expect(lastPort(wrapper).default_value).toBe(true)
  })

  it('keeps the raw string default_value when type is string', async () => {
    const wrapper = mountPanel()
    const vm = setupOf(wrapper)
    vm.form.name = 'sport'
    vm.form.label = 'S Port'
    vm.form.type = 'string'
    vm.form.default = 'hello'
    vm.savePort()
    expect(lastPort(wrapper).default_value).toBe('hello')
  })

  it('keeps the raw string default_value when type is select', async () => {
    const wrapper = mountPanel()
    const vm = setupOf(wrapper)
    vm.form.name = 'selport'
    vm.form.label = 'Sel Port'
    vm.form.type = 'select'
    vm.form.default = 'opt-a'
    vm.savePort()
    expect(lastPort(wrapper).default_value).toBe('opt-a')
  })
})
