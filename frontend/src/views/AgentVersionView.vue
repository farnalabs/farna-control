<template>
  <div class="page-wide py-8">
    <PageHeader :title="$t('views.AgentVersionView.title')" data-testid="agent-version-view-title" />

    <p
      v-if="!versionId"
      class="mt-3 text-sm text-muted-foreground"
      data-testid="agent-version-view-no-version"
    >{{ $t('views.AgentVersionView.no_version') }}</p>

    <template v-else>
      <div v-if="loading" class="mt-4" data-testid="agent-version-view-loading" aria-live="polite">
        <LoadingSpinner :padded="false" size="sm" />
        <span class="sr-only">{{ $t('views.AgentVersionView.loading') }}</span>
      </div>

      <ErrorAlert
        v-else-if="error"
        class="mt-4"
        :message="error"
        :on-retry="load"
        retry-test-id="agent-version-view-retry"
        data-testid="agent-version-view-error"
      />

      <dl
        v-else-if="version"
        class="mt-4 grid grid-cols-1 gap-x-4 gap-y-2 text-sm sm:grid-cols-2"
        data-testid="agent-version-view"
      >
        <div data-testid="agent-version-view-agent">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.agent_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ version.agent_name || version.agent_id }}</dd>
        </div>
        <div data-testid="agent-version-view-version">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.version_label') }}</dt>
          <dd class="text-muted-foreground">v{{ version.version_no }}</dd>
        </div>
        <div data-testid="agent-version-view-version-id">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.version_id_label') }}</dt>
          <dd class="break-all font-mono text-muted-foreground">{{ version.id }}</dd>
        </div>
        <div data-testid="agent-version-view-status">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.status_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ version.status }}</dd>
        </div>
        <div data-testid="agent-version-view-kind">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.kind_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ version.kind }}</dd>
        </div>
        <div data-testid="agent-version-view-source">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.source_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ version.source }}</dd>
        </div>
        <div v-if="version.harness" data-testid="agent-version-view-harness">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.harness_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ version.harness }}</dd>
        </div>
        <div v-if="version.model_class" data-testid="agent-version-view-model">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.model_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ version.model_class }}</dd>
        </div>
        <div v-if="version.parent_version_id" data-testid="agent-version-view-parent">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.parent_label') }}</dt>
          <dd class="break-all font-mono text-muted-foreground">{{ version.parent_version_id }}</dd>
        </div>
        <div v-if="version.resolved_digest" data-testid="agent-version-view-resolved-digest">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.resolved_digest_label') }}</dt>
          <dd class="break-all font-mono text-muted-foreground">{{ version.resolved_digest }}</dd>
        </div>
        <div v-if="version.bundle_digest" data-testid="agent-version-view-bundle-digest">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.bundle_digest_label') }}</dt>
          <dd class="break-all font-mono text-muted-foreground">{{ version.bundle_digest }}</dd>
        </div>
        <div
          v-if="version.required_environment_capabilities && version.required_environment_capabilities.length > 0"
          data-testid="agent-version-view-capabilities"
        >
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.capabilities_label') }}</dt>
          <dd class="flex flex-wrap gap-1 text-muted-foreground">
            <span
              v-for="cap in version.required_environment_capabilities"
              :key="cap"
              class="inline-block rounded bg-muted px-1 font-mono text-[10px]"
            >{{ cap }}</span>
          </dd>
        </div>
        <div v-if="version.published_at" data-testid="agent-version-view-published">
          <dt class="font-medium text-foreground">{{ $t('views.AgentVersionView.published_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ formatDateShort(version.published_at) }}</dd>
        </div>
      </dl>

      <p v-else class="mt-4 text-sm text-muted-foreground" data-testid="agent-version-view-empty">
        {{ $t('views.AgentVersionView.empty') }}
      </p>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { api, type components } from '../lib/api/client'
import { useDataFetch } from '../composables/useDataFetch'
import { formatApiError } from '../lib/api/formatError'
import { formatDateShort } from '../lib/formatDate'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import PageHeader from '../components/shared/PageHeader.vue'

type AgentVersionRead = components['schemas']['AgentVersionReadResponse']

const route = useRoute()
const { t } = useI18n()

const agentId = computed(() => String(route.params.id ?? ''))
const versionId = computed(() => {
  const raw = route.query.version
  if (typeof raw === 'string') return raw
  if (Array.isArray(raw) && typeof raw[0] === 'string') return raw[0]
  return ''
})

const { data: version, error, loading, load } = useDataFetch<AgentVersionRead | null>(
  async () => {
    if (!versionId.value) return { data: null, error: undefined }
    try {
      const response = await api.GET('/api/v1/agents/{agent_id}/versions/{version_id}', {
        params: { path: { agent_id: agentId.value, version_id: versionId.value } },
      })
      if (response.error) return { data: null, error: response.error }
      return { data: response.data as AgentVersionRead, error: undefined }
    } catch (e: unknown) {
      return { data: null, error: { detail: `${t('views.AgentVersionView.load_failed')} ${formatApiError(e)}` } }
    }
  },
  { initialValue: null, immediate: true },
)

watch([agentId, versionId], () => {
  if (versionId.value) void load()
})
</script>
