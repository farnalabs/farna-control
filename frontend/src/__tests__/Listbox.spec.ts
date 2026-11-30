import { mount, type VueWrapper } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import Listbox from '../components/ui/Listbox.vue'

interface ListboxExposed {
  handleKeydown: (event: KeyboardEvent) => void
  activeOptionId?: string
  listboxId: string
  resolvedActiveIndex: number
}

const OPTIONS = [
  { value: 'alpha', label: 'Alpha' },
  { value: 'bravo', label: 'Bravo' },
  { value: 'charlie', label: 'Charlie' },
]

function mountListbox(props: Record<string, unknown> = {}) {
  return mount(Listbox, {
    props: {
      options: OPTIONS,
      activeIndex: 0,
      ariaLabel: 'Results',
      ...props,
    },
  })
}

function exposed(wrapper: VueWrapper): ListboxExposed {
  return wrapper.vm as unknown as ListboxExposed
}

function options(wrapper: VueWrapper) {
  return wrapper.findAll('[role="option"]')
}

function key(name: string): KeyboardEvent {
  return new KeyboardEvent('keydown', { key: name, cancelable: true })
}

describe('Listbox', () => {
  it('renders a named listbox with one option row per option', () => {
    const wrapper = mountListbox()

    const listbox = wrapper.get('[role="listbox"]')
    expect(listbox.attributes('aria-label')).toBe('Results')
    // Not vacuous: the accessible name comes from the prop, not an empty attr.
    expect(listbox.attributes('aria-label')).not.toBe('')
    expect(options(wrapper)).toHaveLength(OPTIONS.length)
    expect(options(wrapper).map(row => row.text())).toEqual(['Alpha', 'Bravo', 'Charlie'])
  })

  it('uses aria-labelledby when the name comes from a visible label', () => {
    const wrapper = mountListbox({ ariaLabel: undefined, ariaLabelledBy: 'results-label' })
    expect(wrapper.get('[role="listbox"]').attributes('aria-labelledby')).toBe('results-label')
    expect(wrapper.get('[role="listbox"]').attributes('aria-label')).toBeUndefined()
  })

  it('marks only the active option aria-selected, driven by the caller index', async () => {
    const wrapper = mountListbox({ activeIndex: 1 })

    let rows = options(wrapper)
    expect(rows[0].attributes('aria-selected')).toBe('false')
    expect(rows[1].attributes('aria-selected')).toBe('true')
    expect(rows[2].attributes('aria-selected')).toBe('false')

    // The caller owns the active index: moving it moves the selected row.
    await wrapper.setProps({ activeIndex: 2 })
    rows = options(wrapper)
    expect(rows[0].attributes('aria-selected')).toBe('false')
    expect(rows[1].attributes('aria-selected')).toBe('false')
    expect(rows[2].attributes('aria-selected')).toBe('true')
  })

  it('clamps a stale caller index onto the last option', () => {
    const wrapper = mountListbox({ activeIndex: 99 })
    const rows = options(wrapper)
    expect(rows[rows.length - 1].attributes('aria-selected')).toBe('true')
    expect(exposed(wrapper).resolvedActiveIndex).toBe(OPTIONS.length - 1)
  })

  it('exposes the listbox id and the active option id for aria-activedescendant', () => {
    const wrapper = mountListbox({ activeIndex: 1 })
    const instance = exposed(wrapper)

    const listbox = wrapper.get('[role="listbox"]')
    expect(instance.listboxId).toBe(listbox.attributes('id'))
    expect(instance.activeOptionId).toBe(options(wrapper)[1].attributes('id'))
    expect(instance.activeOptionId).toBeTruthy()
  })

  it('honours an explicit option id over the generated one', () => {
    const wrapper = mountListbox({
      options: [
        { id: 'explicit-alpha', value: 'alpha', label: 'Alpha' },
        { value: 'bravo', label: 'Bravo' },
      ],
      activeIndex: 0,
    })

    expect(options(wrapper)[0].attributes('id')).toBe('explicit-alpha')
    expect(exposed(wrapper).activeOptionId).toBe('explicit-alpha')
  })

  it('generates a unique listbox id per instance, so two listboxes cannot collide', () => {
    const first = mountListbox()
    const second = mountListbox()
    expect(exposed(first).listboxId).not.toBe(exposed(second).listboxId)
  })

  it('moves the active option with ArrowDown and clamps at the last option', async () => {
    const wrapper = mountListbox({ activeIndex: 0 })
    const event = key('ArrowDown')

    exposed(wrapper).handleKeydown(event)
    expect(event.defaultPrevented).toBe(true)
    expect(wrapper.emitted('update:activeIndex')).toEqual([[1]])

    await wrapper.setProps({ activeIndex: 2 })
    exposed(wrapper).handleKeydown(key('ArrowDown'))
    // At the end it stays put rather than wrapping.
    expect(wrapper.emitted('update:activeIndex')![1]).toEqual([2])
  })

  it('moves the active option with ArrowUp and clamps at the first option', async () => {
    const wrapper = mountListbox({ activeIndex: 2 })

    exposed(wrapper).handleKeydown(key('ArrowUp'))
    expect(wrapper.emitted('update:activeIndex')).toEqual([[1]])

    await wrapper.setProps({ activeIndex: 0 })
    exposed(wrapper).handleKeydown(key('ArrowUp'))
    expect(wrapper.emitted('update:activeIndex')![1]).toEqual([0])
  })

  it('activates the active option on Enter', () => {
    const wrapper = mountListbox({ activeIndex: 1 })
    const event = key('Enter')

    exposed(wrapper).handleKeydown(event)

    expect(event.defaultPrevented).toBe(true)
    expect(wrapper.emitted('select')).toEqual([[OPTIONS[1], 1]])
  })

  it('does nothing on Enter when there are no options', () => {
    const wrapper = mountListbox({ options: [], activeIndex: 0 })

    expect(options(wrapper)).toHaveLength(0)
    expect(exposed(wrapper).activeOptionId).toBeUndefined()
    exposed(wrapper).handleKeydown(key('Enter'))

    expect(wrapper.emitted('select')).toBeUndefined()
  })

  it('emits close on Escape', () => {
    const wrapper = mountListbox()
    const event = key('Escape')

    exposed(wrapper).handleKeydown(event)

    expect(event.defaultPrevented).toBe(true)
    expect(wrapper.emitted('close')).toHaveLength(1)
  })

  it('leaves an unhandled key alone', () => {
    const wrapper = mountListbox()
    const event = key('a')

    exposed(wrapper).handleKeydown(event)

    expect(event.defaultPrevented).toBe(false)
    expect(wrapper.emitted('update:activeIndex')).toBeUndefined()
    expect(wrapper.emitted('select')).toBeUndefined()
    expect(wrapper.emitted('close')).toBeUndefined()
  })

  it('selects a clicked option and makes it active', async () => {
    const wrapper = mountListbox({ activeIndex: 0 })

    await options(wrapper)[2].trigger('click')

    expect(wrapper.emitted('update:activeIndex')).toEqual([[2]])
    expect(wrapper.emitted('select')).toEqual([[OPTIONS[2], 2]])
  })

  it('activates an option on Enter pressed on its row', async () => {
    const wrapper = mountListbox({ activeIndex: 0 })

    const enter = key('Enter')
    options(wrapper)[2].element.dispatchEvent(enter)
    await wrapper.vm.$nextTick()

    // The row's own keydown handler is the keyboard equivalent of a click:
    // without it, Enter on a focused option would not select it.
    expect(enter.defaultPrevented).toBe(true)
    expect(wrapper.emitted('update:activeIndex')).toEqual([[2]])
    expect(wrapper.emitted('select')).toEqual([[OPTIONS[2], 2]])
  })

  it('activates an option on Space pressed on its row', async () => {
    const wrapper = mountListbox({ activeIndex: 0 })

    const space = key(' ')
    options(wrapper)[2].element.dispatchEvent(space)
    await wrapper.vm.$nextTick()

    expect(space.defaultPrevented).toBe(true)
    expect(wrapper.emitted('update:activeIndex')).toEqual([[2]])
    expect(wrapper.emitted('select')).toEqual([[OPTIONS[2], 2]])
  })

  it('keeps focus where it is on a pointer press (mousedown default prevented)', () => {
    const wrapper = mountListbox()
    const press = new MouseEvent('mousedown', { bubbles: true, cancelable: true })

    options(wrapper)[1].element.dispatchEvent(press)

    // The caller's input must not blur when a row is pressed.
    expect(press.defaultPrevented).toBe(true)
    expect(wrapper.emitted('select')).toBeUndefined()
  })

  it('follows the hovered row with the active index', async () => {
    const wrapper = mountListbox({ activeIndex: 0 })

    await options(wrapper)[1].trigger('mouseenter')

    expect(wrapper.emitted('update:activeIndex')).toEqual([[1]])
  })

  it('puts an optional per-option testid on the option row', () => {
    const wrapper = mountListbox({
      options: [
        { value: 'alpha', label: 'Alpha', testid: 'row-alpha' },
        { value: 'bravo', label: 'Bravo' },
      ],
    })

    const rows = options(wrapper)
    expect(rows[0].attributes('data-testid')).toBe('row-alpha')
    expect(rows[1].attributes('data-testid')).toBeUndefined()
  })

  it('lets the caller style the active row differently through optionClass', async () => {
    const wrapper = mountListbox({
      activeIndex: 0,
      optionClass: (_option: unknown, _index: number, active: boolean) =>
        active ? 'row-active' : 'row-idle',
    })

    let rows = options(wrapper)
    expect(rows[0].classes()).toContain('row-active')
    expect(rows[1].classes()).toContain('row-idle')

    await wrapper.setProps({ activeIndex: 1 })
    rows = options(wrapper)
    expect(rows[0].classes()).toContain('row-idle')
    expect(rows[1].classes()).toContain('row-active')
  })
})
