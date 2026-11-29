import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { h } from 'vue'
import StateTabs from '../components/shared/StateTabs.vue'
import type { StateTab } from '../components/shared/StateTabs.vue'

function mountTabs(
  props: Record<string, unknown> = {},
  tabs: StateTab[] = [
    { id: 'alpha', label: 'Alpha' },
    { id: 'beta', label: 'Beta' },
    { id: 'gamma', label: 'Gamma' },
  ],
) {
  return mount(StateTabs, {
    props: { tabs, modelValue: 'alpha', ariaLabel: 'Example sections', ...props },
    attachTo: document.body,
  })
}

function tab(wrapper: ReturnType<typeof mountTabs>, testid: string) {
  return wrapper.get(`[data-testid="${testid}"]`)
}

describe('StateTabs', () => {
  it('exposes the tablist and tab roles with a roving tabindex', () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })
    const list = wrapper.get('[role="tablist"]')

    expect(list.attributes('aria-label')).toBe('Example sections')
    expect(list.attributes('aria-orientation')).toBe('horizontal')
    expect(tab(wrapper, 'example-alpha').attributes('role')).toBe('tab')
    expect(tab(wrapper, 'example-alpha').attributes('aria-selected')).toBe('true')
    expect(tab(wrapper, 'example-alpha').attributes('tabindex')).toBe('0')
    expect(tab(wrapper, 'example-beta').attributes('aria-selected')).toBe('false')
    expect(tab(wrapper, 'example-beta').attributes('tabindex')).toBe('-1')
    expect(tab(wrapper, 'example-gamma').attributes('tabindex')).toBe('-1')
    wrapper.unmount()
  })

  it('names each tab from its label and count', () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Org events', count: 12 },
      { id: 'beta', label: 'System events' },
    ])

    expect(tab(wrapper, 'example-alpha').text()).toContain('Org events')
    expect(tab(wrapper, 'example-alpha').text()).toContain('12')
    expect(tab(wrapper, 'example-beta').text()).toContain('System events')
    wrapper.unmount()
  })

  it('composes ids and aria-controls from the supplied prefixes', () => {
    const wrapper = mountTabs({
      idPrefix: 'panel-tab',
      panelIdPrefix: 'panel-body',
      testidPrefix: 'example',
    })

    expect(tab(wrapper, 'example-alpha').attributes('id')).toBe('panel-tab-alpha')
    expect(tab(wrapper, 'example-alpha').attributes('aria-controls')).toBe('panel-body-alpha')
    expect(tab(wrapper, 'example-beta').attributes('aria-controls')).toBe('panel-body-beta')
    wrapper.unmount()
  })

  it('omits aria-controls when no panel is supplied', () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })

    expect(tab(wrapper, 'example-alpha').attributes('aria-controls')).toBeUndefined()
    wrapper.unmount()
  })

  it('points every tab at one shared panel when panelId is given', () => {
    const wrapper = mountTabs({ panelId: 'shared-panel', testidPrefix: 'example' })

    expect(tab(wrapper, 'example-alpha').attributes('aria-controls')).toBe('shared-panel')
    expect(tab(wrapper, 'example-gamma').attributes('aria-controls')).toBe('shared-panel')
    wrapper.unmount()
  })

  it('emits the tab id on click, including a re-click of the active tab', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })

    await tab(wrapper, 'example-beta').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([['beta']])

    await tab(wrapper, 'example-alpha').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([['beta'], ['alpha']])
    wrapper.unmount()
  })

  it('moves selection and focus with ArrowRight/ArrowLeft, wrapping at both ends', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowRight' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['beta'])
    expect(document.activeElement).toBe(tab(wrapper, 'example-beta').element)

    await wrapper.setProps({ modelValue: 'gamma' })
    await tab(wrapper, 'example-gamma').trigger('keydown', { key: 'ArrowRight' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowLeft' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['gamma'])
    wrapper.unmount()
  })

  it('jumps to the first and last tab with Home and End', async () => {
    const wrapper = mountTabs({ modelValue: 'beta', testidPrefix: 'example' })

    await tab(wrapper, 'example-beta').trigger('keydown', { key: 'Home' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])
    expect(document.activeElement).toBe(tab(wrapper, 'example-alpha').element)

    await tab(wrapper, 'example-beta').trigger('keydown', { key: 'End' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['gamma'])
    expect(document.activeElement).toBe(tab(wrapper, 'example-gamma').element)
    wrapper.unmount()
  })

  it('skips disabled tabs when moving with arrows, Home and End', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha' },
      { id: 'beta', label: 'Beta', disabled: true },
      { id: 'gamma', label: 'Gamma' },
    ])

    expect(tab(wrapper, 'example-beta').attributes('disabled')).toBeDefined()
    expect(tab(wrapper, 'example-beta').attributes('tabindex')).toBe('-1')

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowRight' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['gamma'])
    expect(document.activeElement).toBe(tab(wrapper, 'example-gamma').element)

    await tab(wrapper, 'example-gamma').trigger('keydown', { key: 'ArrowLeft' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])

    await tab(wrapper, 'example-gamma').trigger('keydown', { key: 'Home' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'End' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['gamma'])
    wrapper.unmount()
  })

  it('does not activate a disabled tab on click', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha' },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    await tab(wrapper, 'example-beta').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('keeps the list tabbable at the first enabled tab when nothing is selected', () => {
    const wrapper = mountTabs({ modelValue: 'missing', testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha', disabled: true },
      { id: 'beta', label: 'Beta' },
      { id: 'gamma', label: 'Gamma' },
    ])

    expect(tab(wrapper, 'example-alpha').attributes('tabindex')).toBe('-1')
    expect(tab(wrapper, 'example-beta').attributes('tabindex')).toBe('0')
    wrapper.unmount()
  })

  it('uses Up/Down and a vertical orientation when orientation is vertical', async () => {
    const wrapper = mountTabs({ orientation: 'vertical', testidPrefix: 'example' })

    expect(wrapper.get('[role="tablist"]').attributes('aria-orientation')).toBe('vertical')
    expect(wrapper.classes()).toContain('flex-col')

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowDown' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['beta'])

    await tab(wrapper, 'example-beta').trigger('keydown', { key: 'ArrowUp' })
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowRight' })
    expect(wrapper.emitted('update:modelValue')).toHaveLength(2)
    wrapper.unmount()
  })

  it('renders the custom label slot per tab', () => {
    const wrapper = mount(StateTabs, {
      props: {
        tabs: [{ id: 'alpha', label: 'Alpha' }, { id: 'beta', label: 'Beta' }],
        modelValue: 'alpha',
        ariaLabel: 'Example sections',
        testidPrefix: 'example',
      },
      slots: {
        tab: ({ tab: slotTab }: { tab: StateTab }) =>
          h('span', { class: 'custom-label' }, `Custom ${slotTab.label}`),
      },
      attachTo: document.body,
    })

    expect(wrapper.get('.custom-label').text()).toBe('Custom Alpha')
    expect(wrapper.get('[role="tablist"]').element.contains(wrapper.get('.custom-label').element)).toBe(true)
    wrapper.unmount()
  })

  it('keeps a per-tab action outside the tablist and claims the tabs with aria-owns', () => {
    const wrapper = mount(StateTabs, {
      props: {
        tabs: [{ id: 'alpha', label: 'Alpha' }, { id: 'beta', label: 'Beta' }],
        modelValue: 'alpha',
        ariaLabel: 'Example sections',
        testidPrefix: 'example',
      },
      slots: {
        'tab-trailing': ({ tab: slotTab }: { tab: StateTab }) =>
          h('button', { 'type': 'button', 'data-testid': `close-${slotTab.id}` }, 'x'),
      },
      attachTo: document.body,
    })

    const tablist = wrapper.get('[role="tablist"]')
    // An extra focusable child inside a tablist fails `aria-required-children`,
    // so the tablist stays empty and owns its tabs by id instead.
    expect(tablist.element.children).toHaveLength(0)
    expect(tablist.attributes('aria-label')).toBe('Example sections')
    expect(tablist.attributes('aria-owns')?.split(' ')).toHaveLength(2)

    const ownedIds = wrapper.get('[role="tablist"]').attributes('aria-owns')!.split(' ')
    expect(ownedIds).toHaveLength(2)
    for (const id of ownedIds) {
      const button = wrapper.get(`#${id}`)
      expect(button.attributes('role')).toBe('tab')
      expect(tablist.element.contains(button.element)).toBe(false)
    }

    // The per-tab action renders beside its tab and is not a tab itself.
    expect(wrapper.get('[data-testid="close-beta"]').attributes('role')).toBeUndefined()
    wrapper.unmount()
  })

  it('omits data-testid attributes when no testidPrefix is supplied', () => {
    const wrapper = mountTabs({ idPrefix: 'only-id' })

    for (const button of wrapper.findAll('[role="tab"]')) {
      expect(button.attributes('data-testid')).toBeUndefined()
    }
    wrapper.unmount()
  })

  it('omits data-testid when no testidPrefix is supplied', () => {
    const wrapper = mountTabs()

    expect(wrapper.get('[role="tab"]').attributes('data-testid')).toBeUndefined()
    wrapper.unmount()
  })

  it('keeps the first tab in the tab order when nothing is selected and every tab is disabled', () => {
    const wrapper = mountTabs({ modelValue: 'missing', testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha', disabled: true },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    // No active tab and no enabled fallback: index 0 stays tabbable so the list
    // is never unreachable from the keyboard.
    expect(tab(wrapper, 'example-alpha').attributes('tabindex')).toBe('0')
    expect(tab(wrapper, 'example-beta').attributes('tabindex')).toBe('-1')
    wrapper.unmount()
  })

  it('keeps the first tab tabbable when nothing is selected and every tab is disabled', () => {
    const wrapper = mountTabs({ modelValue: 'missing' }, [
      { id: 'alpha', label: 'Alpha', disabled: true },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    const buttons = wrapper.findAll('button')
    expect(buttons[0].attributes('tabindex')).toBe('0')
    expect(buttons[1].attributes('tabindex')).toBe('-1')
    wrapper.unmount()
  })

  it('handles arrow keys on a fully disabled list without moving selection', () => {
    const wrapper = mountTabs({ modelValue: 'missing', testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha', disabled: true },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    tab(wrapper, 'example-alpha').element.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
    )
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('ignores a keyboard event carrying a modifier', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })

    await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowRight', ctrlKey: true })
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('does nothing when a disabled tab receives a raw click event', () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha' },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    // A real user cannot click a disabled button; a programmatic dispatch still
    // reaches the handler, which must refuse to activate the disabled tab.
    tab(wrapper, 'example-beta').element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('does not activate a disabled tab even if a click reaches it', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha' },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    const beta = tab(wrapper, 'example-beta')
    // A natively-disabled button suppresses clicks; drop the attribute so the
    // click handler runs and the component's own disabled guard can be proven.
    beta.element.removeAttribute('disabled')
    await beta.trigger('click')

    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('moves from a disabled tab to the first enabled tab', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha' },
      { id: 'beta', label: 'Beta', disabled: true },
      { id: 'gamma', label: 'Gamma' },
    ])

    const beta = tab(wrapper, 'example-beta')
    // A disabled button receives no focus, so drop the attribute to let the
    // keydown reach the handler while the tab itself is still disabled.
    beta.element.removeAttribute('disabled')
    await beta.trigger('keydown', { key: 'ArrowRight' })

    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])
    wrapper.unmount()
  })

  it('falls back to the first enabled tab when the eventing tab is not in the enabled set', () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha' },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    tab(wrapper, 'example-beta').element.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
    )
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['alpha'])
    wrapper.unmount()
  })

  it('ignores arrow keys when every tab is disabled', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' }, [
      { id: 'alpha', label: 'Alpha', disabled: true },
      { id: 'beta', label: 'Beta', disabled: true },
    ])

    const alpha = tab(wrapper, 'example-alpha')
    // Drop the native disabled attribute so the keydown reaches the handler;
    // the tab object itself stays disabled, so no enabled neighbour exists.
    alpha.element.removeAttribute('disabled')
    await alpha.trigger('keydown', { key: 'ArrowRight' })

    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('ignores navigation while a modifier key is held', async () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })

    for (const modifier of ['altKey', 'ctrlKey', 'metaKey', 'shiftKey'] as const) {
      await tab(wrapper, 'example-alpha').trigger('keydown', { key: 'ArrowRight', [modifier]: true })
    }

    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('replaces the list wrapper classes with listClass', () => {
    const wrapper = mountTabs({ listClass: 'flex items-center border-b px-2' })

    const list = wrapper.get('[role="tablist"]')
    expect(list.classes()).toContain('border-b')
    expect(list.classes()).toContain('px-2')
    // Replacement, not an append: the default row gap must be gone.
    expect(list.classes()).not.toContain('gap-2')
    wrapper.unmount()
  })

  it('replaces the whole per-tab class string with tabClass', () => {
    const wrapper = mountTabs({
      testidPrefix: 'example',
      tabClass: 'px-3 py-2 text-xs font-medium border-b-2 border-transparent text-muted-foreground',
    })

    for (const id of ['example-alpha', 'example-beta', 'example-gamma']) {
      const classes = tab(wrapper, id).classes()
      expect(classes).toContain('px-3')
      expect(classes).toContain('text-xs')
      expect(classes).toContain('border-b-2')
      // None of the default pill survives, so a caller's strip is not fought
      // by leftover base/size/active classes.
      expect(classes).not.toContain('rounded-lg')
      expect(classes).not.toContain('bg-accent')
      expect(classes).not.toContain('border-input')
    }
    wrapper.unmount()
  })

  it('marks only the active tab with activeClass, with or without tabClass', () => {
    const replaced = mountTabs({
      testidPrefix: 'example',
      tabClass: 'px-3 py-2 text-xs',
      activeClass: 'text-primary-text border-primary',
    })

    expect(tab(replaced, 'example-alpha').classes()).toContain('text-primary-text')
    expect(tab(replaced, 'example-alpha').classes()).toContain('border-primary')
    expect(tab(replaced, 'example-beta').classes()).not.toContain('text-primary-text')
    expect(tab(replaced, 'example-beta').classes()).not.toContain('border-primary')
    replaced.unmount()

    // With the default pill, activeClass replaces just the active half.
    const defaultPill = mountTabs({ testidPrefix: 'example', activeClass: 'bg-accent' })

    expect(tab(defaultPill, 'example-alpha').classes()).toContain('bg-accent')
    expect(tab(defaultPill, 'example-alpha').classes()).toContain('rounded-lg')
    expect(tab(defaultPill, 'example-beta').classes()).not.toContain('bg-accent')
    defaultPill.unmount()
  })

  it('applies inactiveClass to inactive tabs only, mutually exclusive with activeClass', () => {
    const replaced = mountTabs({
      testidPrefix: 'example',
      tabClass: 'px-3 py-2 text-xs border-b-2',
      activeClass: 'text-primary-text border-primary',
      inactiveClass: 'border-transparent text-muted-foreground',
    })

    expect(tab(replaced, 'example-alpha').classes()).toContain('border-primary')
    expect(tab(replaced, 'example-alpha').classes()).not.toContain('border-transparent')
    expect(tab(replaced, 'example-beta').classes()).toContain('border-transparent')
    expect(tab(replaced, 'example-beta').classes()).not.toContain('border-primary')
    replaced.unmount()

    // With the default pill, inactiveClass replaces just the inactive half.
    const defaultPill = mountTabs({ testidPrefix: 'example', inactiveClass: 'bg-background' })

    expect(tab(defaultPill, 'example-alpha').classes()).toContain('bg-accent')
    expect(tab(defaultPill, 'example-alpha').classes()).not.toContain('bg-background')
    expect(tab(defaultPill, 'example-beta').classes()).toContain('bg-background')
    defaultPill.unmount()
  })

  it('keeps the default pill and list classes when the class props are omitted', () => {
    const wrapper = mountTabs({ testidPrefix: 'example' })

    expect(wrapper.get('[role="tablist"]').classes()).toContain('gap-2')
    expect(tab(wrapper, 'example-alpha').classes()).toContain('rounded-lg')
    expect(tab(wrapper, 'example-alpha').classes()).toContain('bg-accent')
    wrapper.unmount()
  })
})
