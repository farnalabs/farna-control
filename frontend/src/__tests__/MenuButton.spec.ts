import { afterEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, nextTick, ref } from 'vue'
import MenuButton from '../components/ui/MenuButton.vue'
import MenuItem from '../components/ui/MenuItem.vue'

interface HarnessState {
  opens: boolean[]
  activated: string[]
}

/**
 * A host that owns the controlled open state, so `update:open` round-trips like
 * a real site's `v-model:open` and Escape can be observed restoring focus.
 */
function makeHarness(options: { disabled?: boolean; haspopup?: 'menu' | 'dialog' } = {}) {
  const state: HarnessState = { opens: [], activated: [] }
  const Harness = defineComponent({
    name: 'MenuButtonHarness',
    setup() {
      const open = ref(false)
      return () => h(
        MenuButton,
        {
          open: open.value,
          'onUpdate:open': (value: boolean) => {
            open.value = value
            state.opens.push(value)
          },
          'data-testid': 'menu-trigger',
          'panel-testid': 'menu-panel',
          'panel-class': 'menu-panel',
          'aria-haspopup': options.haspopup ?? 'menu',
          disabled: options.disabled ?? false,
          'panel-role': options.haspopup === 'dialog' ? 'dialog' : 'menu',
        },
        {
          trigger: () => 'Menu',
          panel: ({ close }: { close: (restoreFocus?: boolean) => void }) => [
            h(MenuItem, {
              'data-testid': 'item-one',
              onClick: () => {
                state.activated.push('one')
                close(true)
              },
            }, () => 'One'),
            h(MenuItem, {
              'data-testid': 'item-two',
              disabled: true,
              onClick: () => state.activated.push('two'),
            }, () => 'Two'),
            h(MenuItem, {
              'data-testid': 'item-three',
              onClick: () => {
                state.activated.push('three')
                close(true)
              },
            }, () => 'Three'),
          ],
        },
      )
    },
  })
  return { Harness, state }
}

function mountHarness(options: { disabled?: boolean; haspopup?: 'menu' | 'dialog' } = {}) {
  const harness = makeHarness(options)
  const wrapper = mount(harness.Harness, { attachTo: document.body })
  return { ...harness, wrapper }
}

function triggerOf(wrapper: VueWrapper) {
  return wrapper.get('[data-testid="menu-trigger"]')
}

async function openWithClick(wrapper: VueWrapper) {
  await triggerOf(wrapper).trigger('click')
  await nextTick()
  await nextTick()
}

afterEach(() => {
  document.body.innerHTML = ''
})

describe('MenuButton', () => {
  it('renders an aria-haspopup menu trigger whose aria-expanded tracks the open panel', async () => {
    const { wrapper } = mountHarness()
    const trigger = triggerOf(wrapper)

    expect(trigger.attributes('aria-haspopup')).toBe('menu')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(false)

    await openWithClick(wrapper)
    expect(trigger.attributes('aria-expanded')).toBe('true')
    expect(wrapper.get('[data-testid="menu-panel"]').attributes('role')).toBe('menu')

    await trigger.trigger('click')
    await nextTick()
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('applies initial-open side effects when mounted already open', async () => {
    const Host = defineComponent({
      name: 'InitiallyOpenHost',
      setup() {
        return () => h(MenuButton, {
          open: true,
          'data-testid': 'menu-trigger',
          'panel-testid': 'menu-panel',
          'panel-class': 'menu-panel',
          'panel-placement': 'anchored',
        }, {
          trigger: () => 'Menu',
          panel: () => [h(MenuItem, { 'data-testid': 'item-one' }, () => 'One')],
        })
      },
    })
    const wrapper = mount(Host, { attachTo: document.body })
    await nextTick()
    await nextTick()

    const panel = wrapper.get('[data-testid="menu-panel"]')
    expect((panel.element as HTMLElement).style.position).toBe('fixed')
    expect(document.activeElement).toBe(wrapper.get('[data-testid="item-one"]').element)
    wrapper.unmount()
  })

  it('opens the panel on Enter, Space and ArrowDown', async () => {
    for (const key of ['Enter', ' ', 'ArrowDown']) {
      const { wrapper, state } = mountHarness()
      await triggerOf(wrapper).trigger('keydown', { key })
      await nextTick()
      await nextTick()
      expect(state.opens.at(-1), `key ${JSON.stringify(key)}`).toBe(true)
      expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(true)
      wrapper.unmount()
    }
  })

  it('returns focus to the trigger when Escape closes the panel', async () => {
    const { wrapper } = mountHarness()
    await openWithClick(wrapper)

    await wrapper.get('[data-testid="item-one"]').trigger('keydown', { key: 'Escape' })
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(false)
    expect(document.activeElement).toBe(triggerOf(wrapper).element)
    wrapper.unmount()
  })

  it('moves focus between enabled items with ArrowDown/ArrowUp/Home/End', async () => {
    const { wrapper } = mountHarness()
    await openWithClick(wrapper)
    const panel = wrapper.get('[data-testid="menu-panel"]')
    const one = wrapper.get('[data-testid="item-one"]').element
    const three = wrapper.get('[data-testid="item-three"]').element

    expect(document.activeElement).toBe(one)

    // ArrowDown skips the disabled middle item.
    await panel.trigger('keydown', { key: 'ArrowDown' })
    expect(document.activeElement).toBe(three)

    // ArrowDown wraps back to the first enabled item.
    await panel.trigger('keydown', { key: 'ArrowDown' })
    expect(document.activeElement).toBe(one)

    await panel.trigger('keydown', { key: 'ArrowUp' })
    expect(document.activeElement).toBe(three)

    await panel.trigger('keydown', { key: 'Home' })
    expect(document.activeElement).toBe(one)

    await panel.trigger('keydown', { key: 'End' })
    expect(document.activeElement).toBe(three)
    wrapper.unmount()
  })

  it('does not trap focus: Tab is left to the browser', async () => {
    const { wrapper } = mountHarness()
    await openWithClick(wrapper)

    const event = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    wrapper.get('[data-testid="menu-panel"]').element.dispatchEvent(event)

    expect(event.defaultPrevented).toBe(false)
    wrapper.unmount()
  })

  it('closes on an outside click but not on a click inside the panel', async () => {
    const { wrapper } = mountHarness()
    await openWithClick(wrapper)

    await wrapper.get('[data-testid="item-one"]').trigger('click')
    await nextTick()
    // The item itself closes through its own handler; reopen for the outside case.
    await openWithClick(wrapper)

    const inside = document.createElement('span')
    wrapper.get('[data-testid="menu-panel"]').element.appendChild(inside)
    inside.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(true)

    const outside = document.createElement('div')
    document.body.appendChild(outside)
    outside.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not open when disabled', async () => {
    const { wrapper, state } = mountHarness({ disabled: true })
    await triggerOf(wrapper).trigger('click')
    await nextTick()
    expect(state.opens).toEqual([])
    expect(wrapper.find('[data-testid="menu-panel"]').exists()).toBe(false)
    expect(triggerOf(wrapper).attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('keeps the dialog-shaped variant available for a dialog panel', async () => {
    const { wrapper } = mountHarness({ haspopup: 'dialog' })
    await openWithClick(wrapper)
    expect(triggerOf(wrapper).attributes('aria-haspopup')).toBe('dialog')
    expect(wrapper.get('[data-testid="menu-panel"]').attributes('role')).toBe('dialog')
    wrapper.unmount()
  })

  it('generates a distinct panel id and aria-controls per instance', async () => {
    const Host = defineComponent({
      name: 'TwoMenusHost',
      setup() {
        const left = ref(false)
        const right = ref(false)
        return () => h('div', [
          h(MenuButton, {
            open: left.value,
            'onUpdate:open': (value: boolean) => { left.value = value },
            'data-testid': 'trigger-left',
            'panel-testid': 'panel-left',
            'close-on-outside-click': false,
          }, { trigger: () => 'Left', panel: () => 'Left panel' }),
          h(MenuButton, {
            open: right.value,
            'onUpdate:open': (value: boolean) => { right.value = value },
            'data-testid': 'trigger-right',
            'panel-testid': 'panel-right',
            'close-on-outside-click': false,
          }, { trigger: () => 'Right', panel: () => 'Right panel' }),
        ])
      },
    })
    const wrapper = mount(Host, { attachTo: document.body })

    await wrapper.get('[data-testid="trigger-left"]').trigger('click')
    await wrapper.get('[data-testid="trigger-right"]').trigger('click')
    await nextTick()
    await nextTick()

    const leftPanel = wrapper.get('[data-testid="panel-left"]')
    const rightPanel = wrapper.get('[data-testid="panel-right"]')
    const leftId = leftPanel.attributes('id')
    const rightId = rightPanel.attributes('id')

    expect(leftId).toBeDefined()
    expect(rightId).toBeDefined()
    expect(leftId).not.toBe(rightId)
    expect(wrapper.get('[data-testid="trigger-left"]').attributes('aria-controls')).toBe(leftId)
    expect(wrapper.get('[data-testid="trigger-right"]').attributes('aria-controls')).toBe(rightId)
    expect(document.querySelectorAll(`#${leftId}`).length).toBe(1)
    expect(document.querySelectorAll(`#${rightId}`).length).toBe(1)
    wrapper.unmount()
  })
})

describe('MenuItem', () => {
  function mountItem(onClick: () => void, disabled = false) {
    const Host = defineComponent({
      name: 'MenuItemHost',
      setup() {
        return () => h(
          MenuItem,
          { disabled, 'data-testid': 'item', onClick },
          () => 'Item',
        )
      },
    })
    return mount(Host)
  }

  it('renders role=menuitem with tabindex=-1 and emits click activation', async () => {
    const onClick = vi.fn()
    const wrapper = mountItem(onClick)
    const item = wrapper.get('[data-testid="item"]')
    expect(item.attributes('role')).toBe('menuitem')
    expect(item.attributes('tabindex')).toBe('-1')

    await item.trigger('click')
    expect(onClick).toHaveBeenCalledTimes(1)
  })

  it('activates on Enter and Space exactly once', async () => {
    const onClick = vi.fn()
    const wrapper = mountItem(onClick)
    const item = wrapper.get('[data-testid="item"]')

    await item.trigger('keydown', { key: 'Enter' })
    await item.trigger('keydown', { key: ' ' })

    expect(onClick).toHaveBeenCalledTimes(2)
  })

  it('is inert when disabled', async () => {
    const onClick = vi.fn()
    const wrapper = mountItem(onClick, true)
    const item = wrapper.get('[data-testid="item"]')

    expect(item.attributes('disabled')).toBeDefined()
    expect(item.attributes('aria-disabled')).toBe('true')
    await item.trigger('click')
    await item.trigger('keydown', { key: 'Enter' })
    expect(onClick).not.toHaveBeenCalled()
  })
})
