import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'

import FolderBreadcrumbs from '../components/ui/FolderBreadcrumbs.vue'

function mountBreadcrumbs(props: Record<string, unknown> = {}) {
  return mount(FolderBreadcrumbs, {
    props: {
      rootLabel: 'All pipelines',
      rootTestid: 'folder-breadcrumb-root',
      ...props,
    },
  })
}

describe('FolderBreadcrumbs', () => {
  it('renders a nav with the given accessible name', () => {
    const wrapper = mountBreadcrumbs({ currentLabel: 'Folder One', ariaLabel: 'Folders' })

    const nav = wrapper.get('nav')
    expect(nav.attributes('aria-label')).toBe('Folders')
  })

  it('falls back to the Breadcrumb accessible name when none is given', () => {
    const wrapper = mountBreadcrumbs({ currentLabel: 'Folder One' })

    expect(wrapper.get('nav').attributes('aria-label')).toBe('Breadcrumb')
  })

  it('renders the root crumb as a real type="button" button carrying the caller testid', () => {
    const wrapper = mountBreadcrumbs({ currentLabel: 'Folder One' })

    const root = wrapper.get('[data-testid="folder-breadcrumb-root"]')
    expect(root.element.tagName).toBe('BUTTON')
    expect(root.attributes('type')).toBe('button')
    expect(root.text()).toBe('All pipelines')
  })

  it('emits root-click when the root crumb is activated', async () => {
    const wrapper = mountBreadcrumbs({ currentLabel: 'Folder One' })

    await wrapper.get('[data-testid="folder-breadcrumb-root"]').trigger('click')

    expect(wrapper.emitted('root-click')).toHaveLength(1)
  })

  it('marks the current folder as the current page', () => {
    const wrapper = mountBreadcrumbs({ currentLabel: 'Folder One' })

    const current = wrapper.get('[aria-current="page"]')
    expect(current.element.tagName).toBe('SPAN')
    expect(current.text()).toBe('Folder One')
    // Exactly one crumb claims to be the current page.
    expect(wrapper.findAll('[aria-current="page"]')).toHaveLength(1)
  })

  it('hides the decorative chevron from assistive technology', () => {
    const wrapper = mountBreadcrumbs({ currentLabel: 'Folder One' })

    const chevron = wrapper.get('svg')
    expect(chevron.attributes('aria-hidden')).toBe('true')
  })

  it('renders nothing when no folder is selected, leaving the heading to the caller', () => {
    const wrapper = mountBreadcrumbs()

    expect(wrapper.find('nav').exists()).toBe(false)
    expect(wrapper.find('[data-testid="folder-breadcrumb-root"]').exists()).toBe(false)
    expect(wrapper.text()).toBe('')
  })

  it('falls a caller class through onto the nav root', () => {
    const wrapper = mount(FolderBreadcrumbs, {
      props: {
        rootLabel: 'All schemas',
        rootTestid: 'schema-list-all-schemas',
        currentLabel: 'Analytics',
      },
      attrs: { class: 'mb-4' },
    })

    const nav = wrapper.get('nav')
    expect(nav.classes()).toContain('mb-4')
    expect(nav.classes()).toContain('flex')
  })
})
