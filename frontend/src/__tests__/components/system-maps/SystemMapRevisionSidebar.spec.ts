import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import SystemMapRevisionSidebar from '../../../components/system-maps/SystemMapRevisionSidebar.vue'

function createWrapper(props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)

  return mount(SystemMapRevisionSidebar, {
    global: {
      plugins: [pinia],
    },
    props: {
      mapId: 'map-1',
      revisions: [],
      activeRevisionId: undefined,
      activeMap: { id: 'map-1', name: 'Test Map' },
      dataTestId: 'system-map-revision-sidebar',
      ...props,
    },
  })
}

describe('SystemMapRevisionSidebar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders revision history title', () => {
    const wrapper = createWrapper()
    expect(wrapper.text()).toContain('revision_history')
  })

  it('shows new draft button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-new-draft"]').exists()).toBe(true)
  })

  it('shows discover button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-sidebar-discover"]').exists()).toBe(true)
  })

  it('emits new-draft when button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-new-draft"]').trigger('click')
    expect(wrapper.emitted('new-draft')).toBeTruthy()
  })

  it('emits discover when button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-sidebar-discover"]').trigger('click')
    expect(wrapper.emitted('discover')).toBeTruthy()
  })

  it('renders revisions sorted by revision_number descending', () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'published', created_at: '2026-01-01T00:00:00Z', published_at: '2026-01-02T00:00:00Z' },
      { id: 'rev-2', revision_number: 2, status: 'archived', created_at: '2026-01-03T00:00:00Z', published_at: '2026-01-04T00:00:00Z' },
      { id: 'rev-3', revision_number: 3, status: 'draft', created_at: '2026-01-05T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions, activeRevisionId: 'rev-2' })
    const revisionButtons = wrapper.findAll('[data-testid^="system-map-revision-"]')
    expect(revisionButtons.length).toBe(3)
    // Should be sorted: rev-3 (3), rev-2 (2), rev-1 (1)
    expect(revisionButtons[0].attributes('data-testid')).toBe('system-map-revision-3')
    expect(revisionButtons[1].attributes('data-testid')).toBe('system-map-revision-2')
    expect(revisionButtons[2].attributes('data-testid')).toBe('system-map-revision-1')
  })

  it('highlights active revision', () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'published', created_at: '2026-01-01T00:00:00Z', published_at: '2026-01-02T00:00:00Z' },
      { id: 'rev-2', revision_number: 2, status: 'draft', created_at: '2026-01-03T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions, activeRevisionId: 'rev-1' })
    const activeButton = wrapper.find('[data-testid="system-map-revision-1"]')
    expect(activeButton.classes()).toContain('border-primary')
    expect(activeButton.classes()).toContain('bg-primary/5')
  })

  it('shows published status badge', () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'published', created_at: '2026-01-01T00:00:00Z', published_at: '2026-01-02T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions })
    const button = wrapper.find('[data-testid="system-map-revision-1"]')
    expect(button.text()).toContain('published')
    expect(button.classes()).toContain('bg-success/10')
  })

  it('shows archived status badge', () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'archived', created_at: '2026-01-01T00:00:00Z', published_at: '2026-01-02T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions })
    const button = wrapper.find('[data-testid="system-map-revision-1"]')
    expect(button.text()).toContain('archived')
    expect(button.classes()).toContain('bg-muted')
  })

  it('shows draft status badge', () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'draft', created_at: '2026-01-01T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions })
    const button = wrapper.find('[data-testid="system-map-revision-1"]')
    expect(button.text()).toContain('draft')
    expect(button.classes()).toContain('bg-warning/10')
  })

  it('shows effective_from date for published revisions', () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'published', created_at: '2026-01-01T00:00:00Z', published_at: '2026-01-02T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions })
    expect(wrapper.text()).toContain('effective_from')
  })

  it('emits select-revision when revision clicked', async () => {
    const revisions = [
      { id: 'rev-1', revision_number: 1, status: 'published', created_at: '2026-01-01T00:00:00Z', published_at: '2026-01-02T00:00:00Z' },
    ]
    const wrapper = createWrapper({ revisions })
    await wrapper.find('[data-testid="system-map-revision-1"]').trigger('click')
    expect(wrapper.emitted('select-revision')).toBeTruthy()
    expect(wrapper.emitted('select-revision')?.[0][0]).toBe('rev-1')
  })

  it('shows no_revisions message when empty', () => {
    const wrapper = createWrapper({ revisions: [] })
    expect(wrapper.text()).toContain('no_revisions')
  })
})
