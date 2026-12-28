import manifest from '@/manifest.yaml'

export interface FeatureRevealDescriptor {
  groupId?: string
  groupKey?: string
  groupLabel?: string
  itemLabel: string
  isSidebarItem: boolean
  groupOrder: number
  sidebarOrder: number
}

interface ManifestRouteEntry {
  name?: string
  breadcrumb?: string
  feature_flag?: string | null
  sidebar_group?: string | null
  sidebar_order?: number | null
  type?: string
}

interface ManifestSidebarGroup {
  label?: string
  labelKey?: string
  order?: number
}

interface ManifestDocument {
  routes: Record<string, ManifestRouteEntry | null>
  sidebar_groups: Record<string, ManifestSidebarGroup>
}

const manifestDocument = manifest as unknown as ManifestDocument

/** Return every manifest route a feature flag reveals in sidebar order. */
export function buildFeatureRevealMap(): Record<string, FeatureRevealDescriptor[]> {
  const map: Record<string, FeatureRevealDescriptor[]> = {}
  for (const [path, entry] of Object.entries(manifestDocument.routes ?? {})) {
    if (!entry?.feature_flag) continue
    const groupId = entry.sidebar_group ?? undefined
    const group = groupId ? manifestDocument.sidebar_groups?.[groupId] : undefined
    const isSidebarItem = Boolean(groupId && entry.type !== 'detail_page')
    const descriptor: FeatureRevealDescriptor = {
      groupId: isSidebarItem ? groupId : undefined,
      groupKey: group?.labelKey,
      groupLabel: group?.label ?? groupId,
      itemLabel: entry.breadcrumb || entry.name || path,
      isSidebarItem,
      groupOrder: group?.order ?? Number.MAX_SAFE_INTEGER,
      sidebarOrder: entry.sidebar_order ?? Number.MAX_SAFE_INTEGER,
    }
    const bucket = map[entry.feature_flag] ?? []
    bucket.push(descriptor)
    map[entry.feature_flag] = bucket
  }
  for (const descriptors of Object.values(map)) {
    descriptors.sort((a, b) => a.groupOrder - b.groupOrder || a.sidebarOrder - b.sidebarOrder)
  }
  return map
}

export const featureRevealMap = buildFeatureRevealMap()
