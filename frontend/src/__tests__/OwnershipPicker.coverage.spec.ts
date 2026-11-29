import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const getMock = vi.fn()

vi.mock('../lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))

import OwnershipPicker from '../components/OwnershipPicker.vue'

const teams = [
  { id: 't1', name: 'Team One', member_count: 1 },
  { id: 't2', name: 'Team Two', member_count: 3 },
]

function mountPicker(props: Record<string, unknown> = {}) {
  return mount(OwnershipPicker, {
    props,
    global: {
      mocks: { $t: (key: string) => key },
    },
  })
}

/** Direct children of a role=menu panel must be menuitems or presentational. */
function expectMenuContentModel(wrapper: ReturnType<typeof mountPicker>) {
  const menu = wrapper.get('[role="menu"]').element as HTMLElement
  const roles = Array.from(menu.children).map((child) => child.getAttribute('role'))
  expect(roles.length).toBeGreaterThan(0)
  expect(roles.every((role) => role === 'menuitem' || role === 'presentation')).toBe(true)
}

describe('OwnershipPicker behavior', () => {
  beforeEach(() => {
    getMock.mockReset()
    getMock.mockResolvedValue({ data: { items: teams }, error: undefined })
  })

  it('loads teams, renders labels, and emits org and team selections', async () => {
    const wrapper = mountPicker({ label: 'Owner', modelValue: { owner_team_id: 't1', visibility: 'team' } })
    await flushPromises()

    expect(wrapper.find('span').text()).toContain('Owner')
    await wrapper.find('button[aria-haspopup="menu"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Team One')
    expect(wrapper.text()).toContain('1')
    expect(wrapper.text()).toContain('3')
    expectMenuContentModel(wrapper)

    const buttons = wrapper.findAll('button')
    await buttons.find((button) => button.text().includes('orgwide'))?.trigger('click')
    await flushPromises()
    // Selecting an option closes the menu, so reopen it for the team pick.
    await wrapper.find('button[aria-haspopup="menu"]').trigger('click')
    await flushPromises()
    const reopened = wrapper.findAll('button')
    await reopened.find((button) => button.text().includes('Team Two'))?.trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([
      [{ owner_team_id: null, visibility: 'org' }],
      [{ owner_team_id: 't2', visibility: 'team' }],
    ])
  })

  it('shows unknown team, loading, API errors, and thrown errors', async () => {
    const unknown = mountPicker({ modelValue: { owner_team_id: 'missing', visibility: 'team' } })
    await flushPromises()
    expect(unknown.text()).toContain('Unknown team')

    let resolveRequest!: (value: unknown) => void
    getMock.mockReturnValueOnce(new Promise((resolve) => { resolveRequest = resolve }))
    const loading = mountPicker()
    await loading.find('button[aria-haspopup="menu"]').trigger('click')
    expect(loading.text()).toContain('loading_teams')
    expectMenuContentModel(loading)
    resolveRequest({ data: { items: [] }, error: undefined })
    await flushPromises()

    getMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'no teams' } })
    const apiError = mountPicker()
    await flushPromises()
    await apiError.find('button[aria-haspopup="menu"]').trigger('click')
    expect(apiError.text()).toContain('Failed to load teams')
    expectMenuContentModel(apiError)

    getMock.mockRejectedValueOnce(new Error('network down'))
    const thrownError = mountPicker()
    await flushPromises()
    await thrownError.find('button[aria-haspopup="menu"]').trigger('click')
    expect(thrownError.text()).toContain('network down')
    expectMenuContentModel(thrownError)
  })

  it('toggles the popover and renders the empty-team state', async () => {
    getMock.mockResolvedValue({ data: { items: [] }, error: undefined })
    const wrapper = mountPicker()
    await flushPromises()
    const trigger = wrapper.find('button[aria-haspopup="menu"]')
    await trigger.trigger('click')
    expect(trigger.attributes('aria-expanded')).toBe('true')
    await trigger.trigger('click')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('hr').exists()).toBe(false)
  })

  it('returns focus to the trigger after a selection', async () => {
    const wrapper = mount(OwnershipPicker, {
      props: { modelValue: { owner_team_id: 't1', visibility: 'team' } },
      global: { mocks: { $t: (key: string) => key } },
      attachTo: document.body,
    })
    await flushPromises()
    const trigger = wrapper.find('button[aria-haspopup="menu"]')
    await trigger.trigger('click')
    await flushPromises()

    const orgItem = wrapper.findAll('button').find((button) => button.text().includes('orgwide'))
    expect(orgItem).toBeTruthy()
    await orgItem!.trigger('click')
    await nextTick()
    await nextTick()

    expect(wrapper.find('[role="menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })
})
