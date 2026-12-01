import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'

import CheckboxGroup from '../components/ui/CheckboxGroup.vue'
import Field from '../components/ui/Field.vue'

const OPTIONS = [
  { value: 'stall', label: 'Stall' },
  { value: 'timeout', label: 'Timeout' },
  { value: 'failure', label: 'Failure' },
]

function mountHarness(template: string, setupState: Record<string, unknown> = {}) {
  const Host = defineComponent({
    components: { CheckboxGroup, Field },
    setup() {
      return setupState
    },
    template,
  })
  return mount(Host)
}

describe('CheckboxGroup', () => {
  it('renders one checkbox per option, checked from the bound array', () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Retry events" :options="options" />', {
      events: ref(['timeout']),
      options: OPTIONS,
    })
    const checkboxes = wrapper.findAll('input[type="checkbox"]')

    expect(checkboxes).toHaveLength(3)
    expect((checkboxes[0].element as HTMLInputElement).checked).toBe(false)
    expect((checkboxes[1].element as HTMLInputElement).checked).toBe(true)
    expect((checkboxes[2].element as HTMLInputElement).checked).toBe(false)
  })

  it('toggling a value on adds it and leaves the other selections untouched', async () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Retry events" :options="options" />', {
      events: ref(['timeout']),
      options: OPTIONS,
    })

    await wrapper.findAll('input[type="checkbox"]')[0].setValue(true)

    expect(wrapper.vm.events).toStrictEqual(['timeout', 'stall'])
  })

  it('toggling the same value off removes it and leaves the other selections untouched', async () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Retry events" :options="options" />', {
      events: ref(['stall', 'failure']),
      options: OPTIONS,
    })

    await wrapper.findAll('input[type="checkbox"]')[0].setValue(false)

    expect(wrapper.vm.events).toStrictEqual(['failure'])
  })

  it('round-trips one option: a second toggle removes it and leaves the other selections untouched', async () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Retry events" :options="options" />', {
      events: ref(['timeout']),
      options: OPTIONS,
    })
    const stall = () => wrapper.findAll('input[type="checkbox"]')[0]

    await stall().setValue(true)

    expect(wrapper.vm.events).toStrictEqual(['timeout', 'stall'])

    await stall().setValue(false)

    expect(wrapper.vm.events).toStrictEqual(['timeout'])
  })

  it('names the group with aria-label or an explicit aria-labelledby target', () => {
    const labelled = mountHarness('<CheckboxGroup v-model="events" aria-label="Retry events" :options="options" />', {
      events: ref([]),
      options: OPTIONS,
    })

    // Native grouping (Web:S6819): a <fieldset> IS the group, and the
    // visually-hidden <legend> carries the aria-label text as its name.
    const group = labelled.get('fieldset')
    expect(group.element.tagName).toBe('FIELDSET')
    expect(group.get('legend').text()).toBe('Retry events')

    const byId = mountHarness(
      `<div>
        <span id="events-heading">Subscribed events</span>
        <CheckboxGroup v-model="events" aria-labelledby="events-heading" :options="options" />
      </div>`,
      { events: ref([]), options: OPTIONS },
    )

    expect(byId.get('fieldset').attributes('aria-labelledby')).toBe('events-heading')
  })

  it('keeps each option testid on its own native checkbox', () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="withTestids" />', {
      events: ref([]),
      withTestids: OPTIONS.map((option) => ({ ...option, testid: `event-${option.value}` })),
    })

    expect(wrapper.get('[data-testid="event-stall"]').attributes('type')).toBe('checkbox')
    expect(wrapper.get('[data-testid="event-failure"]').attributes('type')).toBe('checkbox')
  })

  it('links every label to its own control', () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="options" />', {
      events: ref([]),
      options: OPTIONS,
    })
    const labels = wrapper.findAll('label')
    const ids = labels.map((label) => label.attributes('for'))

    expect(ids).toHaveLength(3)
    expect(new Set(ids).size).toBe(3)
    expect(wrapper.get(`#${ids[0]}`).attributes('type')).toBe('checkbox')
  })

  it('renders the inline layout as a wrapping row and the stack layout as a column', () => {
    const inline = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" layout="inline" :options="options" />', {
      events: ref([]),
      options: OPTIONS,
    })
    const inlineGroup = inline.get('fieldset')

    expect(inlineGroup.classes()).toContain('flex-wrap')
    expect(inlineGroup.classes()).toContain('flex')

    const stacked = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="options" />', {
      events: ref([]),
      options: OPTIONS,
    })
    const stackGroup = stacked.get('fieldset')

    expect(stackGroup.classes()).toContain('flex-col')
    expect(stackGroup.classes()).not.toContain('flex-wrap')
  })

  it('applies the caller option class to every option label', () => {
    const wrapper = mountHarness(
      '<CheckboxGroup v-model="events" aria-label="Events" :options="options" option-class="flex items-center gap-2 text-sm" />',
      { events: ref([]), options: OPTIONS },
    )
    const labels = wrapper.findAll('label')

    expect(labels).toHaveLength(3)
    for (const label of labels) {
      expect(label.classes()).toContain('text-sm')
    }
  })

  it('disables a single option and the whole group', () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="withDisabled" />', {
      events: ref([]),
      withDisabled: [{ ...OPTIONS[0] }, { ...OPTIONS[1], disabled: true }],
    })
    const checkboxes = wrapper.findAll('input[type="checkbox"]')

    expect(checkboxes[0].attributes('disabled')).toBeUndefined()
    expect(checkboxes[1].attributes('disabled')).toBeDefined()

    const disabledGroup = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" disabled :options="options" />', {
      events: ref([]),
      options: OPTIONS,
    })
    for (const checkbox of disabledGroup.findAll('input[type="checkbox"]')) {
      expect(checkbox.attributes('disabled')).toBeDefined()
    }
  })

  it('renders an option description next to its label', () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="richOptions" />', {
      events: ref([]),
      richOptions: [{ value: 'stall', label: 'Stall', description: 'No output for the stall window' }],
    })

    expect(wrapper.text()).toContain('Stall')
    expect(wrapper.text()).toContain('No output for the stall window')
  })

  it('forwards the caller data-testid to the group root', () => {
    const wrapper = mountHarness(
      '<CheckboxGroup v-model="events" aria-label="Events" :options="options" data-testid="events-group" />',
      { events: ref([]), options: OPTIONS },
    )
    const group = wrapper.get('[data-testid="events-group"]')

    expect(group.element.tagName).toBe('FIELDSET')
  })

  it('takes its invalid state and description from an enclosing Field', () => {
    const wrapper = mountHarness(
      `<Field label="Events" help="Pick at least one" error="Required">
        <CheckboxGroup v-model="events" aria-label="Events" :options="options" />
      </Field>`,
      { events: ref([]), options: OPTIONS },
    )
    const group = wrapper.get('fieldset')

    expect(group.attributes('aria-invalid')).toBe('true')
    expect(group.attributes('aria-describedby')).toBeTruthy()
  })

  it('collapses a duplicate selection on the next toggle so the array stays a set', async () => {
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="options" />', {
      events: ref(['stall', 'stall']),
      options: OPTIONS,
    })

    await wrapper.findAll('input[type="checkbox"]')[0].setValue(false)

    expect(wrapper.vm.events).toStrictEqual([])
  })
})

// Guard against a silent contract change: the checked set must be exactly the
// bound array, in the array's order, never derived from the DOM's own state.
describe('CheckboxGroup selection contract', () => {
  it('reflects a programmatic model update in the rendered controls', async () => {
    const events = ref<string[]>(['failure'])
    const wrapper = mountHarness('<CheckboxGroup v-model="events" aria-label="Events" :options="options" />', {
      events,
      options: OPTIONS,
    })

    events.value = ['stall', 'timeout']
    await wrapper.vm.$nextTick()

    const checkboxes = wrapper.findAll('input[type="checkbox"]')
    expect((checkboxes[0].element as HTMLInputElement).checked).toBe(true)
    expect((checkboxes[1].element as HTMLInputElement).checked).toBe(true)
    expect((checkboxes[2].element as HTMLInputElement).checked).toBe(false)
    expect(checkboxes.filter((input) => (input.element as HTMLInputElement).checked)).toHaveLength(2)
  })
})
