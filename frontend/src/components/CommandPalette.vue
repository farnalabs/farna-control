<template>
  <Teleport to="body">
    <dialog
      v-if="isOpen"
      ref="dialogRef"
      class="mx-auto mt-[15vh] w-full max-w-lg rounded-lg border bg-background p-0 text-foreground shadow-xl backdrop:bg-black/50"
      :aria-label="$t('components.CommandPalette.label')"
      @click="onBackdropClick"
      @keydown.escape="close"
      @close="isOpen = false"
    >
      <div class="flex items-center gap-2 border-b px-4">
        <SvgIcon name="Search" class="h-4 w-4 shrink-0 text-muted-foreground" />
        <Input
          id="commandpalette-search-input"
          ref="inputRef"
          v-model="query"
          :aria-label="$t('components.AppLayout.search_pages')"
          :aria-controls="listboxId"
          :aria-activedescendant="activeOptionId"
          :placeholder="$t('components.CommandPalette.search_placeholder')"
          class="h-12 flex-1 rounded-none border-0 bg-transparent p-0 text-sm shadow-none outline-none placeholder:text-muted-foreground focus:ring-0"
          @keydown="onInputKeydown"
        />
      </div>
      <div class="max-h-80 overflow-y-auto p-2" data-cmdk-container>
        <div
          v-if="filteredItems.length === 0 && query.length > 0"
          class="px-3 py-8 text-center text-sm text-muted-foreground"
        >
          {{ $t('components.CommandPalette.no_results') }}
        </div>
        <Listbox
          v-if="paletteOptions.length > 0"
          ref="listboxRef"
          :options="paletteOptions"
          :active-index="selectedIndex"
          :aria-label="$t('components.CommandPalette.label')"
          :option-class="paletteOptionClass"
          @update:active-index="selectedIndex = $event"
          @select="onSelect"
          @close="close"
        >
          <template #option="{ option }">
            <SvgIcon :name="option.value.icon" class="h-4 w-4 shrink-0 text-muted-foreground" />
            <span class="flex-1 truncate">{{ option.value.label }}</span>
            <span
              v-if="option.value.lockedReason"
              class="shrink-0 text-xs text-muted-foreground"
              :data-locked-reason="option.value.lockedReason"
            >
              {{ lockedReasonLabel(option.value.lockedReason) }}
            </span>
            <span v-else class="shrink-0 text-xs text-muted-foreground">{{ option.value.section }}</span>
          </template>
        </Listbox>
      </div>
      <div class="border-t px-4 py-2 text-xs text-muted-foreground text-right">
        &uarr;&darr; navigate &middot; &crarr; open &middot; Esc close
      </div>
    </dialog>
  </Teleport>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import {
  getManifestRouteCandidates,
  getNavGroups,
  getVisibleNavGroups,
  type ManifestRouteCandidate,
  type NavItem,
  type NavVisibilityContext,
} from '../config/navigation'
import { api } from '../lib/api/client'
import { usePlanStore } from '../stores/planStore'
import { decideRoleTierVisibility, featureLockReason, type FeatureLockedReason } from '../router/roleTierVisibility'
import SvgIcon from './SvgIcon.vue'
import Input from './ui/Input.vue'
import Listbox, { type ListboxExposed, type ListboxOption } from './ui/Listbox.vue'
import { useNavVisibilityContext } from '../composables/useNavVisibilityContext'

interface SearchItem {
  label: string
  path: string
  icon: string
  section: string
  /**
   * Present when the route exists and its guards allow the caller, but the
   * route's feature flag resolves disabled. The row stays searchable and
   * carries the resolved `LockedRouteView` reason; the
   * router guard lands the caller on the locked page with the same reason.
   */
  lockedReason?: FeatureLockedReason
  /**
   * Instance-level pages (manifest `system_admin_only`) are not sidebar items,
   * so the nav-membership gate in `searchItems` cannot see their gate. Such an
   * extra applies the system-admin check directly instead of being shown to
   * every user and then bounced by the router guard.
   */
  systemAdminOnly?: boolean
  /**
   * Routes that are not sidebar items carry their access gate on the manifest
   * route (`required_permissions`) rather than a nav entry, so an extra applies
   * the SAME any-of permission check the router guard enforces. A caller
   * without one of these permissions is never offered a link the router would
   * bounce.
   */
  requiredPermissions?: string[]
}

const router = useRouter()
const { t, te } = useI18n()
const planStore = usePlanStore()
const navContext = useNavVisibilityContext()
const isOpen = ref(false)
const query = ref('')
const selectedIndex = ref(0)
const inputRef = ref<InstanceType<typeof Input> | null>(null)
const dialogRef = ref<HTMLDialogElement | null>(null)
const listboxRef = ref<ListboxExposed | null>(null)

// FAR-3299: the candidate set is EVERY concrete manifest route, not the
// sidebar's visible list — a route removed from the nav (or hidden from it)
// stays searchable, and a route the guards refuse is filtered out by the same
// decision the router enforces. Parameters are resolved once from the static
// manifest; each render evaluates the caller's guards against it.
const manifestRouteCandidates = getManifestRouteCandidates()
const manifestRoutePaths = new Set(manifestRouteCandidates.map((candidate) => candidate.path))

// Sections are the manifest's sidebar-group labels (FAR-2605: pipelines,
// controls, runs, configuration, administration, system), so a result never
// advertises a group the sidebar no longer has. A route with no owning group
// falls back to a generic section label rather than a blank one. Every curated
// `path` below is a real route the app serves (FAR-2616): there is no
// /settings hub, so no Settings entry is curated, and no /admin/system hub, so
// the System entry points at the deployment-wide page /admin/system/config.
// Each section resolves through $t() against the same labelKey the sidebar
// group uses, so the palette never drifts into hardcoded English.
const paletteExtras: SearchItem[] = [
  { label: 'Dashboard', path: '/', icon: 'LayoutDashboard', section: t('components.SidebarNav.group_pipelines') },
  { label: 'Pipelines', path: '/pipelines', icon: 'GitFork', section: t('components.SidebarNav.group_pipelines') },
  { label: 'Library', path: '/library', icon: 'BookOpen', section: t('components.SidebarNav.group_pipelines') },
  { label: 'Runs', path: '/runs', icon: 'CirclePlay', section: t('components.SidebarNav.group_runs') },
  { label: 'Checks', path: '/checks', icon: 'CheckSquare', section: t('components.SidebarNav.group_controls') },
  { label: 'Schemas', path: '/schemas', icon: 'Database', section: t('components.SidebarNav.group_pipelines') },
  { label: 'Connectors', path: '/admin/connectors', icon: 'Plug', section: t('components.SidebarNav.group_configuration') },
  { label: 'Organization', path: '/admin/org', icon: 'Building', section: t('components.SidebarNav.group_administration') },
  { label: 'System', path: '/admin/system/config', icon: 'Settings', section: t('components.SidebarNav.group_system'), systemAdminOnly: true },
  { label: 'Cost Management', path: '/admin/costs', icon: 'DollarSign', section: t('components.SidebarNav.group_runs') },
  // FAR-2901 (NAV-3): /agents/new is a form page, not a sidebar item, so it
  // must be curated here or the only way to create an extra agent is the
  // editor's empty-picker link (which disappears once the org has agents). The
  // route carries `agent.create`; gate the palette entry with the same
  // permission so the palette never offers a link the router would bounce.
  { label: 'New Agent', path: '/agents/new', icon: 'Bot', section: t('components.SidebarNav.group_configuration'), requiredPermissions: ['agent.create'] },
  { label: t('components.SidebarNav.item_agents'), path: '/agents', icon: 'Bot', section: t('components.SidebarNav.group_configuration'), requiredPermissions: ['agent.list'] },
  { label: t('components.SidebarNav.item_snippets'), path: '/agents/snippets', icon: 'FileText', section: t('components.SidebarNav.group_configuration'), requiredPermissions: ['snippet.list'] },
]

// FAR-2901 (NAV-3): /agents/:id/edit is per-entity, so a static extra cannot
// point at it. The editable agents are refetched on every palette open and
// surfaced as one entry per agent, giving every existing agent a Cmd+K route
// to its editor and reflecting agents created or updated in the same session.
// Best-effort: a failed or forbidden read simply contributes no entries rather
// than blocking the palette.
const agentEditItems = ref<SearchItem[]>([])
let agentsRequestId = 0

async function loadEditableAgents(): Promise<void> {
  if (!navContext.value.userPermissions.includes('agent.update')) {
    agentEditItems.value = []
    return
  }
  const requestId = ++agentsRequestId
  try {
    const { data, error } = await api.GET('/api/v1/agents')
    if (requestId !== agentsRequestId) return
    if (error) {
      agentEditItems.value = []
      return
    }
    const list = (data as { items?: { id: string; name: string }[] } | undefined)?.items ?? []
    agentEditItems.value = list.map((agent) => ({
      label: t('components.CommandPalette.edit_agent', { name: agent.name }),
      path: `/agents/${agent.id}/edit`,
      icon: 'Bot',
      section: t('components.SidebarNav.group_configuration'),
      requiredPermissions: ['agent.update'],
    }))
  } catch (e) {
    if (requestId !== agentsRequestId) return
    agentEditItems.value = []
    console.warn('[CommandPalette] agent catalog unavailable - edit entries stay hidden', e)
  }
}

watch(
  () => navContext.value.userPermissions.includes('agent.update'),
  (canEdit) => {
    if (canEdit) void loadEditableAgents()
    else agentEditItems.value = []
  },
  { immediate: true },
)

/**
 * Whether a curated (non-sidebar) entry may appear, applying the SAME navbar
 * rules the sidebar uses: if a path resolves to a sidebar item it must be in
 * the visible set (group-level systemAdminOnly + item-level gates already
 * applied), otherwise it stays hidden. An extra whose route the sidebar never
 * lists (an instance-level system page) has no nav entry for that check to
 * read, so it declares its own `systemAdminOnly` flag. A route the sidebar
 * never lists keeps its gate on the manifest route, so an extra declares the
 * same required permissions and is shown only when the caller holds at least
 * one of them (any-of, as the router enforces).
 */
function extraIsVisible(
  extra: SearchItem,
  ctx: NavVisibilityContext,
  seen: Set<string>,
  rawItems: NavItem[],
  visiblePaths: Set<string>,
): boolean {
  if (seen.has(extra.path)) return false
  if (extra.systemAdminOnly && !ctx.isSystemAdmin) return false
  if (extra.requiredPermissions && !extra.requiredPermissions.some((p) => ctx.userPermissions.includes(p))) return false
  const hasNavItem = rawItems.some((i) => i.to === extra.path)
  return !(hasNavItem && !visiblePaths.has(extra.path))
}

function candidateLabel(candidate: ManifestRouteCandidate): string {
  if (candidate.labelKey && te(candidate.labelKey)) return t(candidate.labelKey)
  return candidate.label
}

function candidateSection(candidate: ManifestRouteCandidate): string {
  if (candidate.sectionLabelKey && te(candidate.sectionLabelKey)) return t(candidate.sectionLabelKey)
  return candidate.section || t('components.CommandPalette.section_pages')
}

/**
 * Apply the router guard's predicates to one manifest candidate: the
 * role/entitlement/system-admin/permission/visibility decision (the pure
 * `decideRoleTierVisibility` the navigation guard drives) and then the
 * feature-flag gate. A gate refusal removes the row; a disabled flag keeps the
 * row and names the resolved `LockedRouteView` reason so the caller
 * is never offered a link that silently bounces.
 */
function evaluateCandidate(
  candidate: ManifestRouteCandidate,
  ctx: NavVisibilityContext,
): { allowed: boolean; lockedReason?: FeatureLockedReason } {
  const meta = candidate.meta
  // The palette is a nav surface: like the sidebar, it must not offer a paid
  // capability while the plan is unresolved (the sidebar hides the item until
  // the licence answer lands). The router guard deliberately fails open for a
  // direct deep link, so this check cannot be left to the decision below.
  if (meta.requiredEntitlement && !ctx.planLoaded) return { allowed: false }
  const requiredPermissions = meta.requiredPermissions
  const hasRequiredPermission = !requiredPermissions?.length
    ? true
    : requiredPermissions.some((permission) => ctx.userPermissions.includes(permission))
  const decision = decideRoleTierVisibility({
    meta: {
      requiresSystemAdmin: meta.requiresSystemAdmin,
      requiredRoles: meta.requiredRoles,
      requiredEntitlement: meta.requiredEntitlement,
      visibility: meta.visibility,
    },
    isSystemAdmin: ctx.isSystemAdmin,
    orgRole: ctx.userRole,
    hasRequiredPermission,
    plan: {
      loaded: ctx.planLoaded,
      devMode: ctx.devMode,
      isDemoSession: ctx.isDemoSession,
      hasEntitlement: ctx.isEntitlementGranted,
    },
  })
  if (decision.outcome !== 'allow') return { allowed: false }

  const flag = meta.featureFlag
  if (!flag) return { allowed: true }
  const resolved = planStore.resolveFeatureFlag(flag)
  if (resolved.enabled) return { allowed: true }
  // `entitled` cannot reach here; it is the enabled case.
  const reason = resolved.reason === 'entitled' ? 'unknown' : resolved.reason
  return { allowed: true, lockedReason: featureLockReason(reason) }
}

function lockedReasonLabel(reason: FeatureLockedReason): string {
  switch (reason) {
    case 'feature_organisation':
      return t('components.CommandPalette.reason_feature_organisation')
    case 'feature_instance':
      return t('components.CommandPalette.reason_feature_instance')
    case 'feature_unknown':
      return t('components.CommandPalette.reason_feature_unknown')
  }
}

const searchItems = computed<SearchItem[]>(() => {
  const seen = new Set<string>()
  const items: SearchItem[] = []
  const ctx = navContext.value
  const allowedManifestPaths = new Set<string>()
  for (const candidate of manifestRouteCandidates) {
    const evaluation = evaluateCandidate(candidate, ctx)
    if (!evaluation.allowed) continue
    seen.add(candidate.path)
    allowedManifestPaths.add(candidate.path)
    items.push({
      label: candidateLabel(candidate),
      path: candidate.path,
      icon: candidate.icon,
      section: candidateSection(candidate),
      ...(evaluation.lockedReason ? { lockedReason: evaluation.lockedReason } : {}),
    })
  }
  const extras: SearchItem[] = [...paletteExtras, ...agentEditItems.value]
  const visibleGroups = getVisibleNavGroups(ctx)
  const visiblePaths = new Set(visibleGroups.flatMap((g) => g.items.map((i) => i.to)))
  const rawItems = getNavGroups().flatMap((g) => g.items)
  for (const extra of extras) {
    // A curated path that IS a manifest route obeys that route's guards: an
    // extra must never re-surface a route the guards refused.
    if (manifestRoutePaths.has(extra.path) && !allowedManifestPaths.has(extra.path)) continue
    if (!extraIsVisible(extra, ctx, seen, rawItems, visiblePaths)) continue
    seen.add(extra.path)
    items.push(extra)
  }
  return items
})

const filteredItems = computed(() => {
  const q = query.value.toLowerCase().trim()
  if (!q) return searchItems.value
  return searchItems.value.filter(
    item =>
      item.label.toLowerCase().includes(q) ||
      item.section.toLowerCase().includes(q),
  )
})

// The listbox wants option records whose value is the search item itself.
const paletteOptions = computed<ListboxOption<SearchItem>[]>(() =>
  filteredItems.value.map(item => ({ value: item })),
)

// The primitive owns the listbox/option ids, so the focused input reads them
// back from the exposed instance (`aria-controls` / `aria-activedescendant`).
const listboxId = computed(() => listboxRef.value?.listboxId)
const activeOptionId = computed(() => listboxRef.value?.activeOptionId)

/**
 * Row classes as a function so the active row drops the inactive text colour
 * instead of stacking two conflicting `text-*` utilities.
 */
function paletteOptionClass(
  _option: ListboxOption<SearchItem>,
  _index: number,
  active: boolean,
): string {
  return [
    'flex w-full items-center gap-3 rounded-md px-3 py-2.5 text-left text-sm transition-colors',
    active ? 'bg-accent text-accent-foreground' : 'text-foreground',
  ].join(' ')
}

watch(selectedIndex, (idx) => {
  nextTick(() => {
    const container = document.querySelector('[data-cmdk-container]')
    if (!container) return
    const options = container.querySelectorAll('[role="option"]')
    options[idx]?.scrollIntoView({ block: 'nearest' })
  })
})

watch(filteredItems, () => {
  const count = filteredItems.value.length
  if (count === 0) {
    selectedIndex.value = 0
  } else if (selectedIndex.value > count - 1) {
    selectedIndex.value = count - 1
  }
})

async function open() {
  isOpen.value = true
  query.value = ''
  selectedIndex.value = 0
  void loadEditableAgents()
  await nextTick()
  // A modal palette: showModal() makes the opaque sheet genuinely modal —
  // the background is inert and focus is contained — instead of only looking
  // modal while Tab can still reach the page behind it. Guarded because a
  // second showModal() on an already-open dialog throws InvalidStateError.
  const dialog = dialogRef.value
  if (dialog && !dialog.open) dialog.showModal()
  // The wrapper's root element IS the single native input (PrimeVue renders a
  // bare <input>), so focusing the root focuses the field.
  const input = inputRef.value?.$el as HTMLElement | undefined
  input?.focus()
}

function close() {
  const dialog = dialogRef.value
  if (dialog?.open) dialog.close()
  isOpen.value = false
}

/** A click whose target is the dialog itself is a click on ::backdrop. */
function onBackdropClick(event: MouseEvent) {
  if (event.target === event.currentTarget) close()
}

// `paletteExtras` is exposed so the spec can assert every curated section
// label against the manifest's current sidebar groups (FAR-2605) and every
// curated path against the routes the manifest declares (FAR-2616).
defineExpose({ open, paletteExtras })

function onSelect(option: ListboxOption<SearchItem>) {
  goTo(option.value.path)
}

// The input keeps focus, so the listbox's keyboard contract is invoked from
// here rather than from a focusable option row.
function onInputKeydown(event: KeyboardEvent) {
  listboxRef.value?.handleKeydown(event)
}

function goTo(path: string) {
  close()
  router.push(path)
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && isOpen.value) {
    close()
    return
  }
  if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
    e.preventDefault()
    if (isOpen.value) {
      close()
    } else {
      void open()
    }
  }
}

onMounted(() => {
  document.addEventListener('keydown', handleKeydown)
})

onUnmounted(() => {
  document.removeEventListener('keydown', handleKeydown)
})
</script>
