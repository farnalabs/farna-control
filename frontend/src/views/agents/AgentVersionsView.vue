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
    <div v-else class="mt-6 space-y-3" data-testid="agent-versions-list">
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
import BackLink from '../../components/BackLink.vue'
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
