import { afterEach, describe, expect, it, vi } from 'vitest'

describe('featureReveal', () => {
  afterEach(() => {
    vi.resetModules()
    vi.doUnmock('@/manifest.yaml')
  })

  it('returns an empty map when the manifest has no routes', async () => {
    vi.doMock('@/manifest.yaml', () => ({ default: { sidebar_groups: {}, routes: null } }))
    const { buildFeatureRevealMap } = await import('../composables/featureReveal')
    expect(buildFeatureRevealMap()).toEqual({})
  })

  it('builds sidebar-ordered descriptors from flagged manifest routes', async () => {
    vi.doMock('@/manifest.yaml', () => ({
      default: {
        sidebar_groups: {
          late: { label: 'LATE', labelKey: 'groups.late', order: 2 },
          early: { label: 'EARLY', labelKey: 'groups.early', order: 1 },
          plain: { label: 'Plain group', order: 3 },
        },
        routes: {
          '/plain': { name: 'plain', breadcrumb: 'Plain' },
          '/early-b': { name: 'early-b', breadcrumb: 'Early B', feature_flag: 'flag_a', sidebar_group: 'early', sidebar_order: 20, type: 'page' },
          '/early-a': { name: 'early-a', breadcrumb: 'Early A', feature_flag: 'flag_a', sidebar_group: 'early', sidebar_order: 10, type: 'page' },
          '/late': { name: 'late', feature_flag: 'flag_a', sidebar_group: 'late', sidebar_order: 5, type: 'page' },
          '/plain-page': { name: 'plain-page', breadcrumb: 'Plain page', feature_flag: 'flag_a', sidebar_group: 'plain', sidebar_order: 1, type: 'page' },
          '/ai': { name: 'ai', breadcrumb: 'AI', feature_flag: 'flag_a', sidebar_group: 'assistant', sidebar_order: null, type: 'detail_page' },
        },
      },
    }))
    const { buildFeatureRevealMap } = await import('../composables/featureReveal')
    const map = buildFeatureRevealMap()
    expect(map.flag_a.map((descriptor) => descriptor.itemLabel)).toEqual(['Early A', 'Early B', 'late', 'Plain page', 'AI'])
    expect(map.flag_a[0]).toMatchObject({ groupId: 'early', groupKey: 'groups.early', groupLabel: 'EARLY', isSidebarItem: true, groupOrder: 1, sidebarOrder: 10 })
    expect(map.flag_a[2]).toMatchObject({ groupId: 'late', groupKey: 'groups.late', itemLabel: 'late', groupOrder: 2, sidebarOrder: 5 })
    expect(map.flag_a[3]).toMatchObject({ groupId: 'plain', groupKey: undefined, groupLabel: 'Plain group', itemLabel: 'Plain page', isSidebarItem: true, groupOrder: 3, sidebarOrder: 1 })
    expect(map.flag_a[4]).toMatchObject({ groupId: 'assistant', groupKey: undefined, groupLabel: 'assistant', isSidebarItem: false, groupOrder: Number.MAX_SAFE_INTEGER, sidebarOrder: Number.MAX_SAFE_INTEGER })
  })
})
