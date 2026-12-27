<template>
  <div class="page-wide py-8">
    <BackLink to="/agents" :label="$t('views.AgentVersionsView.back_to_agents')" class="mb-2" data-testid="agent-versions-back-link" />
    <PageHeader :title="$t('views.AgentVersionsView.title')" :subtitle="$t('views.AgentVersionsView.subtitle')" />
    <div v-if="loading" data-testid="agent-versions-loading" aria-live="polite"><LoadingSpinner /></div>
    <ErrorAlert v-else-if="error" :message="error" :on-retry="load" data-testid="agent-versions-error" />
    <EmptyState
      v-else-if="versions.length === 0"
      data-testid="agent-versions-empty"
      :title="$t('views.AgentVersionsView.empty_title')"
      :description="$t('views.AgentVersionsView.empty_description')"
    />
    <template v-else>
      <BaseCard v-if="versions.length > 1" padding="md" class="mt-6" data-testid="agent-versions-compare-controls">
        <h2 class="text-sm font-semibold">{{ $t('views.AgentVersionsView.compare_title') }}</h2>
        <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.AgentVersionsView.compare_note') }}</p>
        <div class="mt-3 grid gap-3 sm:grid-cols-2">
          <div>
            <label for="agent-versions-compare-base" class="mb-1 block text-xs font-medium">
              {{ $t('views.AgentVersionsView.compare_base') }}
            </label>
            <AppSelect
              :model-value="compareBaseId"
              input-id="agent-versions-compare-base"
              :aria-label="$t('views.AgentVersionsView.compare_base')"
              :options="compareVersionOptions"
              option-label="label"
              option-value="value"
              class="w-full"
              data-testid="agent-versions-compare-base"
              @update:model-value="onCompareBaseChange"
            />
          </div>
          <div>
            <label for="agent-versions-compare-target" class="mb-1 block text-xs font-medium">
              {{ $t('views.AgentVersionsView.compare_target') }}
            </label>
            <AppSelect
              :model-value="compareTargetId"
              input-id="agent-versions-compare-target"
              :aria-label="$t('views.AgentVersionsView.compare_target')"
              :options="compareVersionOptions"
              option-label="label"
              option-value="value"
              class="w-full"
              data-testid="agent-versions-compare-target"
              @update:model-value="onCompareTargetChange"
            />
          </div>
        </div>
      </BaseCard>

      <AgentVersionCompare
        v-if="compareActive"
        class="mt-4"
        :base="compareBasePreview"
        :compare="compareTargetPreview"
        :base-label="compareBaseLabel"
        :compare-label="compareTargetLabel"
        :loading="compareLoading"
        :error="compareError"
        :on-retry="runCompare"
      />

      <div class="mt-6 space-y-3" data-testid="agent-versions-list">
        <BaseCard v-for="version in versions" :key="version.id" as="article" :data-testid="`agent-version-${version.id}`">
          <CardHeader
            heading-level="h2"
            header-class="mb-3!"
            :title="$t('views.AgentVersionsView.version_number', { version: version.version_no })"
            :description="`${label('status', version.status)} · ${label('source', version.source)}`"
          >
            <template #actions>
              <Button
                v-if="version.status === 'draft' && canPublish"
                data-testid="agent-version-publish"
                :loading="publishing === version.id"
                :aria-label="$t('views.AgentVersionsView.publish_version', { version: version.version_no })"
                @click="publish(version)"
              >
                {{ $t('views.AgentVersionsView.publish') }}
              </Button>
              <span v-else-if="version.status === 'draft' && permissionsReady" class="self-center text-sm text-muted-foreground" data-testid="agent-version-read-only">
                {{ $t('views.AgentVersionsView.publish_read_only') }}
              </span>
            </template>
          </CardHeader>
          <dl class="grid gap-2 text-xs sm:grid-cols-3">
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentVersionsView.harness') }}</dt>
              <dd>{{ version.harness || $t('common.not_available') }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentVersionsView.digest') }}</dt>
              <dd class="break-all font-mono">{{ version.bundle_digest || version.resolved_digest || $t('common.not_available') }}</dd>
            </div>
            <div>
              <dt class="text-muted-foreground">{{ $t('views.AgentVersionsView.based_on') }}</dt>
              <dd class="font-mono">
                {{ version.parent_version_no != null ? $t('views.AgentVersionsView.version_number', { version: version.parent_version_no }) : $t('common.not_available') }}
              </dd>
            </div>
          </dl>
          <pre v-if="version.prompt_template" class="mt-3 max-h-32 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-xs">{{ safePreview(version.prompt_template) }}</pre>
        </BaseCard>
      </div>
    </template>
    <div v-if="hasMore && !loading" class="mt-4 flex justify-center">
      <Button
        variant="secondary"
        data-testid="agent-versions-load-more"
        :loading="loadingMore"
        @click="loadMore"
      >
        {{ loadingMore ? $t('views.AgentVersionsView.loading_more') : $t('views.AgentVersionsView.load_more') }}
      </Button>
    </div>
    <ErrorAlert
      v-if="loadMoreError"
      :message="loadMoreError"
      :on-retry="loadMore"
      data-testid="agent-versions-load-more-error"
      class="mt-4"
    />
    <Notice v-if="notice" variant="success" live="polite" data-testid="agent-versions-notice" class="mt-4">{{ notice }}</Notice>
    <ErrorAlert v-if="actionError" :message="actionError" :retryable="false" data-testid="agent-versions-action-error" class="mt-4" />
  </div>
</template>
<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import type { components } from '../../lib/api/client'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { usePlanStore } from '../../stores/planStore'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import { asAgentPreviewView, type AgentPreviewView } from '../../composables/useAgentInheritance'
import BackLink from '../../components/BackLink.vue'
import AgentVersionCompare from '../../components/agents/AgentVersionCompare.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import ErrorAlert from '../../components/shared/ErrorAlert.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
import LoadingSpinner from '../../components/shared/LoadingSpinner.vue'
import Notice from '../../components/shared/Notice.vue'
import PageHeader from '../../components/shared/PageHeader.vue'
import BaseCard from '../../components/ui/BaseCard.vue'
import Button from '../../components/ui/Button.vue'
import CardHeader from '../../components/ui/CardHeader.vue'

type Version = components['schemas']['AgentVersionResponse']
const route = useRoute()
const { t, te } = useI18n()
const { safePreview } = useAgentDisplay()
const planStore = usePlanStore()
void planStore.fetchPermissions()

const versions = ref<Version[]>([])
const loading = ref(true)
const loadingMore = ref(false)
const error = ref<string | null>(null)
const loadMoreError = ref<string | null>(null)
const nextCursor = ref<string | null>(null)
const hasMore = ref(false)
const publishing = ref<string | null>(null)
const actionError = ref<string | null>(null)
const compareBaseId = ref('')
const compareTargetId = ref('')
const compareBasePreview = ref<AgentPreviewView | null>(null)
const compareTargetPreview = ref<AgentPreviewView | null>(null)
const compareLoading = ref(false)
const compareError = ref<string | null>(null)
const compareActive = computed(() => Boolean(compareBaseId.value && compareTargetId.value))
const compareVersionOptions = computed(() => [
  { value: '', label: t('views.AgentVersionsView.compare_placeholder') },
  ...versions.value.map((version) => ({
    value: version.id,
    label: t('views.AgentVersionsView.compare_option', {
      version: version.version_no,
      status: label('status', version.status),
    }),
  })),
])
const compareBaseLabel = computed(() => versionLabel(compareBaseId.value))
const compareTargetLabel = computed(() => versionLabel(compareTargetId.value))

function versionLabel(versionId: string): string {
  const version = versions.value.find((item) => item.id === versionId)
  if (!version) return ''
  return t('views.AgentVersionsView.version_number', { version: version.version_no })
}

function onCompareBaseChange(value: unknown): void {
  compareBaseId.value = typeof value === 'string' ? value : ''
  onCompareChange()
}

function onCompareTargetChange(value: unknown): void {
  compareTargetId.value = typeof value === 'string' ? value : ''
  onCompareChange()
}

function onCompareChange(): void {
  void runCompare()
}

async function runCompare(): Promise<void> {
  const baseId = compareBaseId.value
  const targetId = compareTargetId.value
  compareError.value = null
  if (!baseId || !targetId) {
    compareBasePreview.value = null
    compareTargetPreview.value = null
    return
  }
  if (baseId === targetId) {
    compareBasePreview.value = null
    compareTargetPreview.value = null
    compareError.value = t('views.AgentVersionsView.compare_self')
    return
  }
  compareLoading.value = true
  try {
    const path = { agent_id: String(route.params.id) }
    const [baseResponse, targetResponse] = await Promise.all([
      api.GET('/api/v1/agents/{agent_id}/versions/{version_id}/preview', {
        params: { path: { ...path, version_id: baseId } },
      }),
      api.GET('/api/v1/agents/{agent_id}/versions/{version_id}/preview', {
        params: { path: { ...path, version_id: targetId } },
      }),
    ])
    if (baseResponse.error) throw new Error(formatApiError(baseResponse.error))
    if (targetResponse.error) throw new Error(formatApiError(targetResponse.error))
    compareBasePreview.value = asAgentPreviewView(baseResponse.data)
    compareTargetPreview.value = asAgentPreviewView(targetResponse.data)
  } catch (err) {
    compareError.value = formatApiError(err)
    compareBasePreview.value = null
    compareTargetPreview.value = null
  } finally {
    compareLoading.value = false
  }
}
function noticeFromQuery(): string | null {
  const published = route.query.published
  if (typeof published !== 'string' || !published) return null
  const rawDigest = route.query.digest
  const digest = typeof rawDigest === 'string' && rawDigest ? rawDigest : t('common.not_available')
  return t('views.AgentVersionsView.published_notice', { version: published, digest })
}
const notice = ref<string | null>(noticeFromQuery())
const permissionsReady = computed(() => planStore.permissionsSource !== 'none')
const canPublish = computed(() => planStore.userPermissions.includes('agent.publish'))

function label(group: 'status' | 'source', value: string): string {
  const key = `views.AgentVersionsView.${group}.${value}`
  return te(key) ? t(key) : value
}
async function load(): Promise<void> {
  loading.value = true
  error.value = null
  loadMoreError.value = null
  nextCursor.value = null
  hasMore.value = false
  try {
    const response = await api.GET('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: String(route.params.id) }, query: { limit: 100 } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    versions.value = response.data?.items ?? []
    nextCursor.value = response.data?.next_cursor ?? null
    hasMore.value = Boolean(response.data?.has_more)
  } catch (err) {
    error.value = formatApiError(err)
  } finally { loading.value = false }
}
async function loadMore(): Promise<void> {
  if (loadingMore.value || !hasMore.value || !nextCursor.value) return
  loadingMore.value = true
  loadMoreError.value = null
  try {
    const response = await api.GET('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: String(route.params.id) }, query: { limit: 100, cursor: nextCursor.value } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    versions.value = [...versions.value, ...(response.data?.items ?? [])]
    nextCursor.value = response.data?.next_cursor ?? null
    hasMore.value = Boolean(response.data?.has_more)
  } catch (err) {
    loadMoreError.value = formatApiError(err)
  } finally {
    loadingMore.value = false
  }
}
async function publish(version: Version): Promise<void> {
  publishing.value = version.id
  actionError.value = null
  notice.value = null
  try {
    const response = await api.POST('/api/v1/agents/{agent_id}/versions/{version_id}/publish', {
      params: { path: { agent_id: String(route.params.id), version_id: version.id } },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    const published = response.data
    notice.value = t('views.AgentVersionsView.published_notice', {
      version: published?.version_no ?? version.version_no,
      digest: published?.bundle_digest || published?.resolved_digest || t('common.not_available'),
    })
    await load()
  } catch (err) {
    actionError.value = formatApiError(err)
  } finally {
    publishing.value = null
  }
}
void load()
</script>
