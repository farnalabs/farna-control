<template>
  <nav
    :aria-label="t('components.PageTabs.section_navigation')"
    class="page-tabs-wrapper"
    role="tablist"
  >
    <div class="page-tabs-scroll">
      <component
        :is="entry.externalHref ? 'a' : 'router-link'"
        v-for="entry in renderedTabs"
        :key="entry.tab.to"
        v-bind="tabLinkAttrs(entry)"
        class="page-tab"
        :class="{ active: isActive(entry.tab.to), locked: !!entry.lock }"
        :aria-current="isActive(entry.tab.to) ? 'page' : undefined"
        role="tab"
        :aria-selected="isActive(entry.tab.to) ? 'true' : 'false'"
        :aria-label="entry.lock ? entry.lock.aria : undefined"
        :title="entry.lock ? entry.lock.tooltip : undefined"
        @click="$emit('tab-click', entry.tab)"
      >
        <!-- FAR-47: a plan-locked tab keeps its space in the bar (never
             removed) and leads with the padlock; the tab itself links to the
             public pricing page so the upgrade path is one click away.
             FAR-3324: the link points at the PUBLIC pricing page, matching
             FeatureGate — the old in-app /settings/license target opened in a
             new tab and bounced an administrator who could not reach it. -->
        <LockIcon :locked="!!entry.lock" :tooltip="entry.lock?.tooltip" />
        <component :is="entry.tab.icon" v-if="entry.tab.icon" class="h-4 w-4 shrink-0" />
        <span>{{ entry.tab.label }}</span>
        <span
          v-if="entry.tab.badge !== undefined"
          class="page-tab-badge"
          :class="badgeClass(entry.tab.badgeVariant)"
        >
          {{ entry.tab.badge }}
        </span>
      </component>
    </div>
  </nav>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import type { Component } from 'vue'
import { useI18n } from 'vue-i18n'
import { getActivePinia } from 'pinia'
import { usePlanStore } from '../stores/planStore'
import { PRICING_URL } from '../lib/pricing'
import { safeExternalUrl } from '../lib/safeUrl'
import LockIcon from './LockIcon.vue'
import manifest from '@/manifest.yaml'

export interface Tab {
  label: string
  /**
   * This tab's destination. It may carry a query string (e.g.
   * `/library?section=collections`); every query pair is matched against the
   * current route when resolving the active tab, so tabs that sub-select a
   * view on one path stay distinguishable.
   *
   * The plan-lock lookup resolves the bare path against `manifest.routes`
   * verbatim (a query/hash is stripped first), so a query-bearing `to` still
   * resolves its route metadata.
   */
  to: string
  icon?: Component
  badge?: number | string
  badgeVariant?: 'primary' | 'warning' | 'destructive'
  dataTestId?: string
  /**
   * Marks the tab whose query selects the route's DEFAULT state — the state
   * the route resolves to when its query keys are absent (e.g. `/library`
   * renders the `native` section because `?section=native` is the default).
   * Without this flag a query-bearing tab is active only when every one of its
   * query pairs is present on the current route.
   */
  defaultQuery?: boolean
}

/** Copy + accessible name for a plan-locked tab. */
interface TabLock {
  tooltip: string
  aria: string
}

interface ManifestRouteEntry {
  required_entitlement?: string | null
}

const manifestRoutes =
  (manifest as { routes?: Record<string, ManifestRouteEntry | undefined> }).routes ?? {}

function requiredEntitlement(to: string): string | null {
  return manifestRoutes[parseTabTarget(to).path]?.required_entitlement ?? null
}

const { t } = useI18n()

const props = defineProps<{
  tabs: Tab[]
}>()

defineEmits<{
  (event: 'tab-click', tab: Tab): void
}>()

const route = useRoute()
const planStore = getActivePinia() ? usePlanStore() : null

interface RenderedTab {
  tab: Tab
  lock: TabLock | null
  href: string
  /**
   * The destination when the shared `safeExternalUrl` guard classifies it as a
   * validated absolute http(s) URL; `null` means it is not an external sink and
   * must be routed by RouterLink.
   */
  externalHref: string | null
}

/**
 * FAR-47: commercially gated tabs are never hidden — they stay in the bar,
 * occupy their space, and render a padlock + upgrade tooltip linking to the
 * public pricing page. FAR-2665: the locked state is resolved from the route's
 * `required_entitlement` and the plan payload's entitlement grant (the same
 * source the router guard and sidebar use), so every PageTabs consumer gets it
 * without per-view wiring.
 *
 * FAR-3324: a locked tab links to the PUBLIC pricing page (PRICING_URL), and
 * the destination is classified by `safeExternalUrl` — the mandatory guard for
 * every value reaching an `:href` sink — so a tab `to` that is not a validated
 * absolute http(s) URL is still routed internally rather than handed to a raw
 * anchor.
 */
const renderedTabs = computed<RenderedTab[]>(() =>
  props.tabs.map((tab) => {
    const lock = lockFor(tab)
    const href = lock ? PRICING_URL : tab.to
    return { tab, lock, href, externalHref: safeExternalUrl(href) }
  }),
)

/**
 * Link attributes for one tab. A value `safeExternalUrl` accepted opens in a
 * new tab with `noopener noreferrer`; anything else is routed by RouterLink.
 */
function tabLinkAttrs(entry: RenderedTab): Record<string, string> {
  const link: Record<string, string> = entry.externalHref
    ? { href: entry.externalHref, target: '_blank', rel: 'noopener noreferrer' }
    : { to: entry.href }
  const testId = entry.lock ? 'page-tab-locked' : entry.tab.dataTestId
  if (testId) link['data-testid'] = testId
  return link
}

function lockFor(tab: Tab): TabLock | null {
  const entitlement = requiredEntitlement(tab.to)
  // A route with no entitlement is free on every plan, so it is never locked.
  if (!entitlement) return null
  // Until the plan payload resolves the licence answer is unknown. Locking
  // here would flash a padlock at an entitled user and then flip it off
  // (FAR-47 review). Leave the tab unlocked until the plan has resolved — the
  // analogue of the sidebar's `planLoaded` gating in config/navigation.ts.
  if (!planStore?.loaded) return null
  if (planStore.hasEntitlement(entitlement)) return null
  const plan = planStore.getEntitlementLabel(entitlement)
  return {
    tooltip: t('components.PageTabs.available_on_plan', { plan }),
    aria: t('components.PageTabs.locked_aria', { label: tab.label, plan }),
  }
}

function isActive(to: string): boolean {
  return activeTabValue.value === to
}

/** A `to` split into the path the tab lives on and its query pairs. */
interface TabTarget {
  path: string
  query: Array<{ key: string; value: string }>
}

/**
 * Split a tab destination into its path and query pairs. A `to` may be a bare
 * path, carry a query (`/library?section=collections`) or a hash, or any of those
 * combined; only the path is used for prefix matching.
 */
function parseTabTarget(to: string): TabTarget {
  const hashIndex = to.indexOf('#')
  const withoutHash = hashIndex === -1 ? to : to.slice(0, hashIndex)
  const queryIndex = withoutHash.indexOf('?')
  const path = queryIndex === -1 ? withoutHash : withoutHash.slice(0, queryIndex)
  const rawQuery = queryIndex === -1 ? '' : withoutHash.slice(queryIndex + 1)
  const query = Array.from(
    new URLSearchParams(rawQuery).entries(),
    ([key, value]) => ({ key, value }),
  )
  return { path, query }
}

/**
 * Every string value the current route holds for one query key. Vue Router
 * types `query` values as `string | null | (string | null)[]`, and the object
 * itself is absent in some mounts, so normalise defensively rather than
 * assuming a string.
 */
function routeQueryValues(key: string): string[] {
  const value: unknown = route?.query?.[key]
  if (typeof value === 'string') return [value]
  if (Array.isArray(value)) return value.filter((entry): entry is string => typeof entry === 'string')
  return []
}

function pathMatches(routePath: string, tabPath: string): boolean {
  return routePath === tabPath || routePath.startsWith(tabPath + '/')
}

/**
 * Generic query matching: a tab without a query matches on path alone; a tab
 * with query pairs is active when the route carries every pair. A tab marked
 * `defaultQuery` additionally matches when none of its keys are on the route —
 * i.e. it is the state the route falls back to.
 */
function queryMatches(tab: Tab, query: TabTarget['query']): boolean {
  if (query.length === 0) return true
  const allKeysAbsent = query.every((pair) => routeQueryValues(pair.key).length === 0)
  if (tab.defaultQuery && allKeysAbsent) return true
  return query.every((pair) => routeQueryValues(pair.key).includes(pair.value))
}

/**
 * The single tab that represents the current location. The most specific match
 * wins: the longest matching path first (so a nested route highlights its own
 * tab rather than its parent), then the most query pairs (so a query-selected
 * view highlights over a plainer sibling on the same path).
 */
const activeTabValue = computed<string | null>(() => {
  const routePath: unknown = route?.path
  if (typeof routePath !== 'string' || routePath === '') return null

  let active: { to: string; pathLength: number; queryCount: number } | null = null
  for (const tab of props.tabs) {
    const target = parseTabTarget(tab.to)
    if (!pathMatches(routePath, target.path)) continue
    if (!queryMatches(tab, target.query)) continue

    const candidate = { to: tab.to, pathLength: target.path.length, queryCount: target.query.length }
    const moreSpecific =
      active === null
      || candidate.pathLength > active.pathLength
      || (candidate.pathLength === active.pathLength && candidate.queryCount > active.queryCount)
    if (moreSpecific) active = candidate
  }
  return active?.to ?? null
})

function badgeClass(variant?: 'primary' | 'warning' | 'destructive'): string {
  switch (variant) {
    case 'warning':
      return 'badge-warning'
    case 'destructive':
      return 'badge-destructive'
    default:
      return 'badge-primary'
  }
}
</script>

<style scoped>
.page-tabs-wrapper {
  margin-bottom: 1.5rem;
}

.page-tabs-scroll {
  display: flex;
  flex-direction: row;
  gap: 0.25rem;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  -ms-overflow-style: none;
  scrollbar-width: none;
  mask-image: linear-gradient(to right, black calc(100% - 3rem), transparent 100%);
  -webkit-mask-image: linear-gradient(to right, black calc(100% - 3rem), transparent 100%);
  border-radius: var(--radius-lg);
  background-color: hsl(var(--muted) / 0.5);
  padding: 0.375rem;
}

.page-tabs-scroll::-webkit-scrollbar {
  display: none;
}

.page-tab {
  display: inline-flex;
  align-items: center;
  gap: 0.375rem;
  padding: 0.375rem 0.75rem;
  font-size: 0.875rem;
  font-weight: 500;
  color: hsl(var(--muted-foreground));
  border-radius: var(--radius-md);
  border: 1px solid transparent;
  text-decoration: none;
  white-space: nowrap;
  flex-shrink: 0;
  transition: color var(--duration-fast) var(--ease-out),
              background-color var(--duration-fast) var(--ease-out),
              border-color var(--duration-fast) var(--ease-out),
              box-shadow var(--duration-fast) var(--ease-out);
}

@media (hover: hover) and (pointer: fine) {
  .page-tab:hover {
    color: hsl(var(--foreground));
    background-color: hsl(var(--accent));
  }
}

.page-tab:active {
  transform: scale(0.97);
}

.page-tab.active {
  color: hsl(var(--primary-text));
  background-color: hsl(var(--background));
  border-color: hsl(var(--border));
  box-shadow: 0 1px 3px 0 rgb(0 0 0 / 0.1), 0 1px 2px -1px rgb(0 0 0 / 0.1);
  font-weight: 600;
}

.page-tab-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 1.25rem;
  height: 1.25rem;
  padding: 0 0.375rem;
  border-radius: 9999px;
  font-size: 0.7rem;
  font-weight: 600;
  line-height: 1;
}

.badge-primary {
  background-color: hsla(var(--primary) / 0.12);
  color: hsl(var(--primary-text));
}

.badge-warning {
  background-color: hsla(var(--warning) / 0.12);
  color: hsl(var(--warning-text));
}

.badge-destructive {
  background-color: hsla(var(--destructive) / 0.12);
  color: hsl(var(--destructive-text));
}

@media (max-width: 640px) {
  .page-tabs-wrapper {
    border-bottom: 1px solid hsl(var(--border));
  }

  .page-tabs-scroll {
    background-color: transparent;
    border-radius: 0;
    padding: 0;
    mask-image: none;
    -webkit-mask-image: none;
    /* WCAG 2.5.8 target-offset: more spacing between adjacent tab targets on mobile */
    gap: 0.5rem;
  }

  .page-tab {
    padding: 0.5rem 0.75rem;
    border: none;
    border-radius: 0;
    border-bottom: 2px solid transparent;
    /* WCAG 2.5.8 target size: never below 24px tall on mobile */
    min-height: 2rem;
  }

  .page-tab:hover {
    background-color: transparent;
    color: hsl(var(--foreground));
  }

  .page-tab.active {
    background-color: transparent;
    box-shadow: none;
    border-color: hsl(var(--primary));
  }
}

@media (prefers-reduced-motion: reduce) {
  .page-tab {
    transition: none;
  }
}
</style>
