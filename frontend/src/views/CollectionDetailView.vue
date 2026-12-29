<template>
  <div class="page-wide py-8">
    <div v-if="loading" class="text-center py-12 text-muted-foreground">
      {{ $t('views.LibraryView.loading') }}
    </div>
    <ErrorAlert
      v-else-if="error"
      :message="error"
      :on-retry="load"
      role="alert"
    />
    <div v-else-if="collection" class="max-w-2xl mx-auto mt-6 space-y-4">
      <PageHeader :title="collection.name" :subtitle="$t('views.CollectionDetail.subtitle')" />
      <div class="text-sm text-muted-foreground">
        {{
          collection.status === 'published'
            ? $t('views.LibraryView.collection_status_published')
            : $t('views.LibraryView.collection_status_draft')
        }}
      </div>
      <p v-if="collection.description" class="text-sm">{{ collection.description }}</p>
      <DataCard
        v-if="prerequisites.length > 0"
        padding="md"
        :data-testid="'collection-detail-prerequisites'"
      >
        <h3 class="text-sm font-medium mb-1">
          {{ $t('views.CollectionDetail.prerequisites') }}
        </h3>
        <ul class="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
          <li v-for="(prerequisite, index) in prerequisites" :key="`${prerequisite.kind}-${index}`">
            {{ prerequisite.label }}
          </li>
        </ul>
      </DataCard>
      <div>
        <h3 class="text-sm font-medium mb-1">
          {{ $t('views.LibraryView.collection_manifest_pins') }}
        </h3>
        <ul v-if="(collection.manifest_pins || []).length" class="space-y-1">
          <li v-for="(pin, i) in collection.manifest_pins" :key="i" class="text-sm font-mono">
            {{ pin.slug }}@{{ pin.version }}
          </li>
        </ul>
        <p v-else class="text-sm text-muted-foreground">
          {{ $t('views.LibraryView.collection_empty_pins') }}
        </p>
      </div>
      <!-- Install action: published collections only (FAR-826, ADR 032) -->
      <div v-if="collection.status === 'published'" class="flex justify-end">
        <Button :disabled="installing" data-testid="collection-install" @click="install">
          {{
            installing
              ? $t('views.CollectionDetail.installing')
              : $t('views.CollectionDetail.install')
          }}
        </Button>
      </div>
      <!--
        FAR-1669: install is a non-idempotent POST (creates a CollectionInstall),
        so a Retry that re-fires after a lost response could double-install.
        retryable=false — the Install button above is the retry path.
      -->
      <ErrorAlert
        v-if="installError"
        :message="installError"
        :retryable="false"
        role="alert"
        aria-live="assertive"
        data-testid="collection-install-error"
      />
      <!--
        FAR-759: upgrade is a non-idempotent POST — retryable=false; the
        Upgrade button on the install row is the retry path.
      -->
      <ErrorAlert
        v-if="upgradeError"
        :message="upgradeError"
        :retryable="false"
        role="alert"
        aria-live="assertive"
        data-testid="collection-upgrade-error"
      />
      <!--
        FAR-1231: this warning is only actionable if it is ANNOUNCED. An
        aria-live region is announced when it is ALREADY on the page and its
        content changes — a region that enters the DOM in the same mutation as
        its own text is silently missed (WCAG 4.1.3). So the announcing
        container mounts unconditionally and stays empty, and only the warning
        block is added once an install returns manifest warnings. Same shape as
        the persistent status regions in AnalyzeRunButton / RunnerStatusStrip.

        `empty:sr-only` is load-bearing, not cosmetic. While empty the region
        must STAY EXPOSED to assistive tech but stay OUT OF FLOW, so
        space-y-4 on the parent contributes no phantom gap. `empty:hidden`
        would compile to `display: none`, which drops the region from the
        accessibility tree and reinstates the exact bug above — no screen
        reader announces a region that was display:none when it populated.
        Once the warning lands the element is no longer :empty, so the rule
        stops matching and the visible box lays out as a plain block div.
      -->
      <div
        aria-live="polite"
        class="empty:sr-only"
        data-testid="collection-install-warnings-live"
      >
        <Notice
          v-if="installWarnings.length > 0"
          variant="warning"
          :icon="false"
          data-testid="collection-install-warnings"
        >
          <h3 class="text-sm font-medium">
            {{ $t('views.CollectionDetail.install_warnings_title') }}
          </h3>
          <p class="mt-1 text-sm">
            {{ $t('views.CollectionDetail.install_warnings_action') }}
          </p>
          <ul class="mt-2 list-disc space-y-1 pl-5 text-sm">
            <li v-for="(warning, index) in installWarnings" :key="`${index}-${warning}`">
              {{ warning }}
            </li>
          </ul>
        </Notice>
      </div>
      <div v-if="collection.status === 'draft'" class="flex justify-end">
        <Button :disabled="publishing" data-testid="collection-publish" @click="publish">
          {{
            publishing
              ? $t('views.LibraryView.collection_publishing')
              : $t('views.LibraryView.collection_publish')
          }}
        </Button>
      </div>
      <!--
        FAR-1669: publish mutates collection status — not idempotent, so no
        auto-retry. retryable=false — the Publish button above is the retry path.
      -->
      <ErrorAlert
        v-if="publishError"
        :message="publishError"
        :retryable="false"
        role="alert"
      />

      <!-- Installs section (FAR-764) -->
      <div v-if="installs.length > 0" class="border-t pt-4 space-y-4">
        <h3 class="text-sm font-medium">
          {{ $t('views.CollectionDetail.installs_title') }}
        </h3>
        <DataCard
          v-for="install in installs"
          :key="install.install_id"
          padding="md"
        >
          <div class="space-y-3">
            <div class="flex items-center justify-between">
              <div class="text-sm">
                <span class="font-medium">v{{ install.collection_version || '?' }}</span>
                <span class="ml-2 text-muted-foreground">
                  {{ $t('views.CollectionDetail.install_status', { status: install.status }) }}
                </span>
              </div>
              <div class="flex items-center gap-2">
                <span
                  v-if="install.registry_sourced"
                  class="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-800 dark:bg-amber-900/30 dark:text-amber-300"
                >
                  {{ $t('views.CollectionDetail.registry_sourced') }}
                </span>
                <span
                  v-if="install.agents_granted"
                  class="inline-flex items-center gap-1 rounded-full bg-green-100 px-2 py-0.5 text-xs font-medium text-green-800 dark:bg-green-900/30 dark:text-green-300"
                >
                  {{ $t('views.CollectionDetail.agents_granted') }}
                </span>
                <Button
                  v-if="install.registry_sourced && !install.agents_granted"
                  size="sm"
                  :disabled="granting === install.install_id"
                  data-testid="collection-grant-agents"
                  @click="grantAgents(install.install_id)"
                >
                  {{
                    granting === install.install_id
                      ? $t('views.CollectionDetail.granting')
                      : $t('views.CollectionDetail.grant_agents')
                  }}
                </Button>
                <!-- FAR-759: update-available surfacing + operator-initiated upgrade -->
                <span
                  v-if="install.update_available"
                  class="inline-flex items-center gap-1 rounded-full bg-blue-100 px-2 py-0.5 text-xs font-medium text-blue-800 dark:bg-blue-900/30 dark:text-blue-300"
                  data-testid="collection-update-available"
                >
                  {{
                    $t('views.CollectionDetail.update_available', {
                      version: install.available_version || '?',
                    })
                  }}
                </span>
                <Button
                  v-if="install.update_available"
                  size="sm"
                  :disabled="upgrading === install.install_id"
                  data-testid="collection-upgrade"
                  @click="upgrade(install.install_id)"
                >
                  {{
                    upgrading === install.install_id
                      ? $t('views.CollectionDetail.upgrading')
                      : $t('views.CollectionDetail.upgrade')
                  }}
                </Button>
              </div>
            </div>

            <!-- Connector checklist (FAR-762/764) -->
            <div
              v-if="install.connector_checklist && install.connector_checklist.length > 0"
              class="space-y-2"
            >
              <h4 class="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                {{ $t('views.CollectionDetail.connector_checklist') }}
              </h4>
              <div
                v-for="(entry, ci) in displayConnectorChecklist(install.connector_checklist)"
                :key="ci"
                class="flex items-center justify-between rounded border px-3 py-2 text-sm"
              >
                <div class="flex items-center gap-2">
                  <span
                    class="inline-block h-2 w-2 rounded-full"
                    :class="
                      entry.status === 'configured+bound'
                        ? 'bg-success'
                        : entry.status === 'configured'
                          ? 'bg-yellow-500'
                          : 'bg-destructive'
                    "
                  />
                  <span class="font-mono text-xs">{{ entry.connector_type_id }}</span>
                </div>
                <div class="flex items-center gap-2">
                  <span class="text-xs text-muted-foreground">{{ entry.status }}</span>
                  <Button
                    v-if="entry.status !== 'configured+bound'"
                    as="router-link"
                    :to="`/admin/connectors`"
                    variant="primary"
                    size="sm"
                    class="text-xs"
                    data-testid="collection-create-connector"
                  >
                    {{ $t('views.CollectionDetail.create_connector') }}
                  </Button>
                </div>
              </div>
            </div>

            <!-- Runnability -->
            <div v-if="install.runnable" class="text-xs text-success-text">
              {{ $t('views.CollectionDetail.runnable') }}
            </div>
            <div v-else class="space-y-2">
              <p class="text-xs text-muted-foreground">
                {{ $t('views.CollectionDetail.not_runnable') }}
              </p>
              <!--
                FAR-2973: readiness names every unmet requirement, including one
                per review tier with no model backend bound, so an operator can
                see exactly what is missing instead of a generic "not runnable".
              -->
              <ul
                v-if="installUnmet(install).length > 0"
                class="list-disc space-y-1 pl-5 text-xs text-warning-text"
                data-testid="collection-install-unmet"
              >
                <li v-for="requirement in installUnmet(install)" :key="`${requirement.code}-${requirement.detail}`">
                  {{ requirement.detail }}
                </li>
              </ul>
              <!-- The fix, in place: complete the mapping without uninstalling. -->
              <Button
                v-if="installUnboundTiers(install).length > 0"
                size="sm"
                data-testid="collection-complete-tier-mapping"
                @click="openTierMapping(install)"
              >
                {{ $t('views.CollectionDetail.complete_tier_mapping') }}
              </Button>
            </div>
          </div>
        </DataCard>
      </div>

      <!--
        FAR-2973: complete an existing install's tier → backend mapping without
        uninstalling. FormDialog is the shared modal, so focus moves into the
        dialog on open and returns to the triggering button on close, and Escape
        closes it (no keyboard trap).
      -->
      <Notice
        v-if="tierMappingSaved"
        variant="success"
        live="polite"
        :icon="false"
        padding="sm"
        class="text-sm"
        data-testid="collection-tier-mapping-saved"
      >
        {{ $t('views.CollectionDetail.tier_mapping_saved') }}
      </Notice>
      <FormDialog
        v-model:open="tierMappingOpen"
        :title="$t('views.CollectionDetail.tier_mapping_title')"
        :description="$t('views.CollectionDetail.tier_mapping_description')"
        :confirm-text="$t('views.CollectionDetail.tier_mapping_save')"
        :confirm-loading-text="$t('views.CollectionDetail.tier_mapping_saving')"
        :confirm-disabled="tierMappingBackends.length === 0"
        :loading="tierMappingSaving"
        cancel-test-id="collection-tier-mapping-cancel"
        confirm-test-id="collection-tier-mapping-save"
        width="32rem"
        @confirm="saveTierMapping"
      >
        <ErrorAlert
          v-if="tierMappingError"
          class="mb-3"
          :message="tierMappingError"
          :retryable="false"
          role="alert"
          aria-live="assertive"
        />
        <div v-if="tierMappingBackendsLoading" class="space-y-3 py-2" aria-hidden="true">
          <SkeletonBlock height-class="h-10 w-full" />
          <SkeletonBlock height-class="h-10 w-full" />
          <SkeletonBlock height-class="h-10 w-full" />
        </div>
        <TierBackendMappingFields
          v-else
          v-model="tierMappingDraft"
          :backends="tierMappingBackends"
          :disabled="tierMappingSaving"
        />
      </FormDialog>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, computed } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import Button from '../components/ui/Button.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import DataCard from '../components/ui/DataCard.vue'
import FormDialog from '../components/shared/FormDialog.vue'
import SkeletonBlock from '../components/shared/SkeletonBlock.vue'
import TierBackendMappingFields from '../components/library/TierBackendMappingFields.vue'
import { readPrerequisites } from '../components/library/prerequisites'
import {
  type TierBackendMapping,
  suggestTierBackendMapping,
  toMappingPayload,
  unboundReviewTiers,
} from '../lib/reviewTiers'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'

type CollectionInstallResponse = components['schemas']['CollectionInstallResponse']

interface ReadinessRequirement {
  code: string
  detail: string
}

interface InstallReadiness {
  runnable: boolean
  unmet: ReadinessRequirement[]
}

interface ModelBackendOption {
  id: string
  name: string
  display_name?: string | null
}

interface CollectionPin {
  slug: string
  version: string
}

interface ConnectorChecklistEntry {
  connector_type_id: string
  status: string
  requirement_group?: string
  alternative_group?: string
}

type ConnectorGroupKey = 'requirement_group' | 'alternative_group'

interface ConnectorGroup {
  key: ConnectorGroupKey
  group: string
}

function connectorGroup(entry: ConnectorChecklistEntry): ConnectorGroup | null {
  if (entry.requirement_group) {
    return { key: 'requirement_group', group: entry.requirement_group }
  }
  if (entry.alternative_group) {
    return { key: 'alternative_group', group: entry.alternative_group }
  }
  return null
}

function displayConnectorChecklist(entries: ConnectorChecklistEntry[] | null): ConnectorChecklistEntry[] {
  const standalone: ConnectorChecklistEntry[] = []
  const groups = new Map<string, { key: ConnectorGroupKey; members: ConnectorChecklistEntry[] }>()
  for (const entry of entries ?? []) {
    const classification = connectorGroup(entry)
    if (classification) {
      const current = groups.get(classification.group) ?? { key: classification.key, members: [] }
      current.members.push(entry)
      groups.set(classification.group, current)
    } else {
      standalone.push(entry)
    }
  }
  for (const [group, { key, members }] of groups) {
    const satisfied = members.find((entry) => entry.status === 'configured+bound') ?? members.find((entry) => entry.status === 'configured')
    const collapsed: ConnectorChecklistEntry = {
      connector_type_id: satisfied
        ? `${group}: ${satisfied.connector_type_id}`
        : `${group}: ${members.map((entry) => entry.connector_type_id).join(' | ')}`,
      status: satisfied?.status ?? 'missing',
    }
    collapsed[key] = group
    standalone.push(collapsed)
  }
  return standalone
}

interface ResolvedManifest extends Record<string, unknown> {
  warnings?: unknown
}

interface CollectionInstall {
  install_id: string
  collection_id: string
  collection_version: string | null
  organisation_id: string
  status: string
  registry_sourced: boolean
  agents_granted: boolean
  resolved_manifest: ResolvedManifest | null
  connector_checklist: ConnectorChecklistEntry[] | null
  installed_entities: Record<string, unknown> | null
  runnable: boolean
  readiness?: InstallReadiness | null
  update_available?: boolean
  available_version?: string | null
  created_at: string
}

interface CollectionDetail {
  id: string
  name: string
  slug: string
  status: string | null
  description: string | null
  manifest_pins: CollectionPin[] | null
  content_json?: Record<string, unknown> | null
}

const route = useRoute()
const { t } = useI18n()

const collection = ref<CollectionDetail | null>(null)
const prerequisites = computed(() => readPrerequisites(collection.value?.content_json))
const installs = ref<CollectionInstall[]>([])
const loading = ref(true)
const error = ref<string | null>(null)
const publishing = ref(false)
const publishError = ref<string | null>(null)
const granting = ref<string | null>(null)
const installing = ref(false)
const installError = ref<string | null>(null)
const installWarnings = ref<string[]>([])
const upgrading = ref<string | null>(null)
const upgradeError = ref<string | null>(null)

// FAR-2973: complete an existing install's tier → backend mapping in place.
const tierMappingOpen = ref(false)
const tierMappingInstallId = ref<string | null>(null)
const tierMappingDraft = ref<TierBackendMapping>({})
const tierMappingBackends = ref<ModelBackendOption[]>([])
const tierMappingBackendsLoading = ref(false)
const tierMappingSaving = ref(false)
const tierMappingError = ref<string | null>(null)
const tierMappingSaved = ref(false)

/**
 * The mapping an install RECORDED, or null when its entry declared no mapping
 * step. Mirrors the backend's guard: a missing key means nothing is unbound, so
 * an ordinary entry never grows a mapping requirement from this view.
 */
function installMapping(install: CollectionInstall): TierBackendMapping | null {
  const raw = install.resolved_manifest?.tier_backend_mapping
  if (raw === null || typeof raw !== 'object' || Array.isArray(raw)) return null
  return raw as TierBackendMapping
}

function installUnmet(install: CollectionInstall): ReadinessRequirement[] {
  return install.readiness?.unmet ?? []
}

function installUnboundTiers(install: CollectionInstall): string[] {
  const mapping = installMapping(install)
  return mapping === null ? [] : unboundReviewTiers(mapping)
}

async function loadTierMappingBackends(): Promise<void> {
  if (tierMappingBackends.value.length > 0 || tierMappingBackendsLoading.value) return
  tierMappingBackendsLoading.value = true
  try {
    const { data, error: err } = await api.GET('/api/v1/model-backends', {
      params: { query: { page_size: 100 } },
    })
    if (err) {
      tierMappingError.value = formatApiError(err)
      return
    }
    tierMappingBackends.value = (data?.items ?? []).map((backend) => ({
      id: backend.id,
      name: backend.name,
      display_name: backend.display_name,
    }))
  } catch (e) {
    tierMappingError.value = formatApiError(e)
  } finally {
    tierMappingBackendsLoading.value = false
  }
}

/**
 * Open the editor for one install, seeded from what the install ALREADY binds
 * so saving never silently changes a tier the operator had chosen. Any tier the
 * install leaves unbound takes the first backend as a SUGGESTION.
 */
async function openTierMapping(install: CollectionInstall): Promise<void> {
  tierMappingInstallId.value = install.install_id
  tierMappingDraft.value = { ...installMapping(install) }
  tierMappingError.value = null
  tierMappingSaved.value = false
  tierMappingOpen.value = true
  await loadTierMappingBackends()
  tierMappingDraft.value = suggestTierBackendMapping(
    tierMappingDraft.value,
    tierMappingBackends.value.map((backend) => backend.id),
  )
}

async function saveTierMapping(): Promise<void> {
  const installId = tierMappingInstallId.value
  if (!installId || tierMappingSaving.value) return
  tierMappingSaving.value = true
  tierMappingError.value = null
  tierMappingSaved.value = false
  try {
    const { data, error: err } = await api.PATCH(
      '/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/tier-backend-mapping',
      {
        params: {
          path: {
            primitive_id: String(route.params.id),
            install_id: installId,
          },
        },
        body: { tier_backend_mapping: toMappingPayload(tierMappingDraft.value) },
      },
    )
    if (err || !data) {
      tierMappingError.value = err ? formatApiError(err) : t('views.CollectionDetail.tier_mapping_error')
      return
    }
    // The response is the install as it now reads, so the card reflects the new
    // readiness (and the unbound-tier action disappears) without a refetch. The
    // generated ``CollectionInstallResponse`` is the wire contract; the view's
    // local ``CollectionInstall`` only narrows its nested shapes.
    const updated: CollectionInstallResponse = data
    const idx = installs.value.findIndex((i) => i.install_id === installId)
    if (idx >= 0) {
      installs.value[idx] = updated as CollectionInstall
    }
    tierMappingSaved.value = true
    tierMappingOpen.value = false
    tierMappingInstallId.value = null
  } catch (e) {
    tierMappingError.value = formatApiError(e)
  } finally {
    tierMappingSaving.value = false
  }
}

function resolvedManifestWarnings(manifest: ResolvedManifest | null | undefined): string[] {
  const warnings = manifest?.warnings
  if (!Array.isArray(warnings)) return []
  return warnings.filter((warning): warning is string => typeof warning === 'string' && warning.trim().length > 0)
}

async function load() {
  loading.value = true
  error.value = null
  try {
    const { data, error: err } = await api.GET('/api/v1/libraries/{primitive_id}', {
      params: { path: { primitive_id: String(route.params.id) } },
    })
    if (err) {
      error.value = formatApiError(err)
      return
    }
    if (!data) {
      error.value = t('views.LibraryView.collection_failed_to_load')
      return
    }
    collection.value = data as unknown as CollectionDetail

    // Load installs for this collection.
    await loadInstalls()
  } catch (e) {
    error.value = formatApiError(e)
  } finally {
    loading.value = false
  }
}

async function loadInstalls() {
  const { data: installData, error: installErr } = await api.GET(
    '/api/v1/libraries/collections/{primitive_id}/installs',
    {
      params: { path: { primitive_id: String(route.params.id) } },
    },
  )
  if (!installErr && installData) {
    const listResp = installData as unknown as { items: CollectionInstall[] }
    installs.value = listResp.items || []
    // The backend orders the list newest-first (created_at desc), so this is the
    // most recent install's warnings. The guard is deliberate: install() has
    // already rendered the warnings from the authoritative install RESPONSE, so
    // only refresh when the list actually carries some — an empty or not-yet-
    // visible refetch must not wipe a warning the operator is acting on.
    const listed = resolvedManifestWarnings(installs.value[0]?.resolved_manifest)
    if (listed.length > 0) installWarnings.value = listed
  }
}

async function install() {
  installing.value = true
  installError.value = null
  try {
    const { data, error: err } = await api.POST(
      '/api/v1/libraries/collections/{primitive_id}/install',
      {
        params: { path: { primitive_id: String(route.params.id) } },
      },
    )
    if (err || !data) {
      installError.value = err ? formatApiError(err) : t('views.CollectionDetail.install_failed')
      return
    }
    installWarnings.value = resolvedManifestWarnings(
      (data as unknown as CollectionInstall).resolved_manifest,
    )
    // Refetch so the installs section renders the new install record —
    // provenance, connector checklist, runnability, and for registry-sourced
    // collections the default-deny state with its Grant Access control.
    //
    // Guarded separately from the install above: this is a follow-up READ, not
    // part of the install outcome. api.GET rejects on a transport failure, and
    // letting that reach installError would report "install failed" for an
    // install that succeeded — directly contradicting the re-provision warning
    // already on screen. A failed refetch just leaves the previous records.
    try {
      await loadInstalls()
    } catch {
      // Non-fatal: the install succeeded and its warnings are already shown.
    }
  } catch (e) {
    installError.value = formatApiError(e)
  } finally {
    installing.value = false
  }
}

async function publish() {
  publishing.value = true
  publishError.value = null
  try {
    const { data, error: err } = await api.POST(
      '/api/v1/libraries/collections/{primitive_id}/publish',
      {
        params: { path: { primitive_id: String(route.params.id) } },
      },
    )
    if (err) {
      publishError.value = formatApiError(err)
      return
    }
    const updated = data as unknown as { status: string | null }
    if (collection.value) collection.value.status = updated.status
  } catch (e) {
    publishError.value = formatApiError(e)
  } finally {
    publishing.value = false
  }
}

async function grantAgents(installId: string) {
  granting.value = installId
  try {
    const { data, error: err } = await api.POST(
      '/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/grant',
      {
        params: {
          path: {
            primitive_id: String(route.params.id),
            install_id: installId,
          },
        },
      },
    )
    if (err) {
      error.value = formatApiError(err)
      return
    }
    // Update the install in the list.
    const updated = data as unknown as CollectionInstall
    const idx = installs.value.findIndex((i) => i.install_id === installId)
    if (idx >= 0) {
      installs.value[idx] = updated
    }
  } catch (e) {
    error.value = formatApiError(e)
  } finally {
    granting.value = null
  }
}

async function upgrade(installId: string) {
  upgrading.value = installId
  upgradeError.value = null
  try {
    const { error: err } = await api.POST(
      '/api/v1/libraries/collections/{primitive_id}/installs/{install_id}/upgrade',
      {
        params: {
          path: {
            primitive_id: String(route.params.id),
            install_id: installId,
          },
        },
      },
    )
    if (err) {
      upgradeError.value = formatApiError(err)
      return
    }
    // The upgrade succeeded — refetch so the card renders the new version
    // and the update-available badge clears. Same non-fatal treatment as
    // the post-install refetch: a failed READ must not report a failed
    // upgrade.
    try {
      await loadInstalls()
    } catch {
      // Non-fatal: the upgrade already succeeded server-side.
    }
  } catch (e) {
    upgradeError.value = formatApiError(e)
  } finally {
    upgrading.value = null
  }
}

onMounted(load)
</script>
