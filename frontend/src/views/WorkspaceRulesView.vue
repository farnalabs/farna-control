<template>
  <div class="page-wide" data-testid="workspace-rules">
    <PageHeader
      :title="$t('views.WorkspaceRulesView.title')"
      :subtitle="$t('views.WorkspaceRulesView.subtitle')"
    />

    <p class="mt-4 max-w-3xl text-sm text-muted-foreground">
      {{ $t('views.WorkspaceRulesView.intro') }}
    </p>

    <div v-if="loading" class="mt-6 space-y-6" data-testid="workspace-rules-loading">
      <output class="sr-only" aria-live="polite">{{ $t('views.WorkspaceRulesView.loading') }}</output>
      <CardSkeleton v-for="n in 4" :key="n" class="p-6" :lines="3" />
    </div>

    <ErrorAlert
      v-else-if="unavailable"
      :message="$t('views.WorkspaceRulesView.unavailable')"
      :on-retry="load"
      retry-test-id="workspace-rules-retry"
      class="mt-6"
      data-testid="workspace-rules-unavailable"
    />

    <div v-else-if="state" class="mt-6 space-y-6" data-testid="workspace-rules-content">
      <section
        class="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-muted/30 p-3 text-xs"
        aria-live="polite"
        data-testid="workspace-rules-provenance"
      >
        <span
          class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
          data-testid="workspace-rules-detection-only-label"
        >
          {{ $t('views.WorkspaceRulesView.detection_only_label') }}
        </span>
        <span
          class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
          data-testid="workspace-rules-provenance-label"
        >
          {{ $t('views.WorkspaceRulesView.provenance_reported') }}
        </span>
        <span
          v-if="state.provenance?.author"
          class="text-muted-foreground"
          data-testid="workspace-rules-provenance-author"
        >
          {{ state.provenance.author }}
        </span>
        <p class="w-full text-muted-foreground" data-testid="workspace-rules-disclosure">
          {{ state.disclosure }}
        </p>
      </section>

      <BaseCard as="section" padding="lg" data-testid="workspace-rules-drift-card">
        <CardHeader
          heading-level="h2"
          :title="$t('views.WorkspaceRulesView.drift_title')"
          :description="$t('views.WorkspaceRulesView.drift_help')"
        />
        <p class="mt-2 flex flex-wrap items-center gap-2">
          <Badge :variant="driftVariant(state.drift.state)" data-testid="workspace-rules-drift-state">
            {{ driftLabel(state.drift.state) }}
          </Badge>
          <span
            class="text-sm text-muted-foreground"
            data-testid="workspace-rules-drift-detail"
          >
            {{ state.drift.detail }}
          </span>
        </p>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="workspace-rules-repository-source">
        <CardHeader
          heading-level="h2"
          :title="$t('views.WorkspaceRulesView.source_title')"
          :description="$t('views.WorkspaceRulesView.source_help')"
        />
        <a
          v-if="state.repository_source?.url"
          :href="state.repository_source.url"
          target="_blank"
          rel="noopener noreferrer"
          class="mt-2 inline-flex text-sm font-medium text-primary-text hover:underline"
          data-testid="workspace-rules-source-link"
        >
          {{ state.repository_source.url }}
        </a>
        <EmptyState
          v-else
          variant="bare"
          :title="$t('views.WorkspaceRulesView.source_missing')"
          class="mt-2"
          data-testid="workspace-rules-source-missing"
        />
        <p v-if="state.repository_source?.ref" class="mt-1 text-xs text-muted-foreground">
          {{ $t('views.WorkspaceRulesView.source_ref', { ref: state.repository_source.ref }) }}
        </p>
        <ul
          v-if="state.repository_source?.files?.length"
          class="mt-3 space-y-2"
          data-testid="workspace-rules-source-files"
        >
          <li
            v-for="file in state.repository_source.files"
            :key="file.path"
            class="rounded-md border border-border p-2"
            data-testid="workspace-rules-source-file"
          >
            <p class="font-mono text-xs">{{ file.path }}</p>
            <pre class="mt-1 overflow-x-auto whitespace-pre-wrap text-xs text-muted-foreground">{{ file.content }}</pre>
          </li>
        </ul>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="workspace-rules-compiled-artefact">
        <CardHeader
          heading-level="h2"
          :title="$t('views.WorkspaceRulesView.artefact_title')"
          :description="$t('views.WorkspaceRulesView.artefact_help')"
        />
        <p class="mt-2">
          <span
            class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 text-xs font-medium text-foreground"
            data-testid="workspace-rules-read-only-label"
          >
            {{ $t('views.WorkspaceRulesView.read_only_label') }}
          </span>
        </p>
        <template v-if="state.compiled_artefact">
          <p class="mt-3 text-xs text-muted-foreground">
            {{ $t('views.WorkspaceRulesView.artefact_digest_label') }}
            <span class="font-mono" data-testid="workspace-rules-artefact-digest">{{ state.compiled_artefact.digest }}</span>
          </p>
          <p class="mt-1 text-xs text-muted-foreground">
            {{ $t('views.WorkspaceRulesView.artefact_stack', { stack: state.compiled_artefact.stack_tuple }) }}
          </p>
          <BaseCard
            v-for="(document, index) in state.compiled_artefact.documents"
            :key="documentKey(document, index)"
            as="article"
            padding="sm"
            class="mt-3"
            data-testid="workspace-rules-document"
          >
            <p class="font-mono text-xs">{{ document.source_path }} → {{ document.target_path }}</p>
            <p class="mt-1 text-xs text-muted-foreground">{{ document.kind }} · {{ document.display_name }}</p>
            <pre
              class="mt-2 overflow-x-auto whitespace-pre-wrap text-xs"
              data-testid="workspace-rules-document-content"
            >{{ document.content }}</pre>
          </BaseCard>
        </template>
        <EmptyState
          v-else
          variant="bare"
          :title="$t('views.WorkspaceRulesView.artefact_missing')"
          class="mt-3"
          data-testid="workspace-rules-artefact-missing"
        />
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="workspace-rules-projected-files">
        <CardHeader
          heading-level="h2"
          :title="$t('views.WorkspaceRulesView.projected_title')"
          :description="$t('views.WorkspaceRulesView.projected_help')"
        />
        <EmptyState
          v-if="!state.projected_files?.length"
          variant="bare"
          :title="$t('views.WorkspaceRulesView.projected_empty')"
          class="mt-2"
          data-testid="workspace-rules-projected-empty"
        />
        <ul v-else class="mt-2 space-y-2">
          <li
            v-for="file in state.projected_files"
            :key="file.path"
            class="rounded-md border border-border p-2 text-xs"
            data-testid="workspace-rules-projected-file"
          >
            <p class="font-mono">{{ file.path }}</p>
            <p class="mt-1 flex flex-wrap items-center gap-2 text-muted-foreground">
              <span
                class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
                data-testid="workspace-rules-projected-provenance"
              >{{ $t('views.WorkspaceRulesView.provenance_reported') }}</span>
              <span
                class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
                data-testid="workspace-rules-projected-detection-only"
              >{{ $t('views.WorkspaceRulesView.detection_only_label') }}</span>
              <span>{{ file.author }}</span>
            </p>
          </li>
        </ul>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="workspace-rules-detection-only-outputs">
        <CardHeader
          heading-level="h2"
          :title="$t('views.WorkspaceRulesView.detection_only_outputs_title')"
          :description="$t('views.WorkspaceRulesView.detection_only_outputs_help')"
        />
        <EmptyState
          v-if="!state.detection_only_outputs?.length"
          variant="bare"
          :title="$t('views.WorkspaceRulesView.detection_only_outputs_empty')"
          class="mt-2"
          data-testid="workspace-rules-detection-only-outputs-empty"
        />
        <ul v-else class="mt-2 space-y-2">
          <li
            v-for="(output, index) in state.detection_only_outputs"
            :key="outputKey(output, index)"
            class="rounded-md border border-border p-2 text-xs"
            data-testid="workspace-rules-detection-only-output-row"
          >
            <p class="font-mono">{{ output.source_name }}</p>
            <p class="mt-1 flex flex-wrap items-center gap-2 text-muted-foreground">
              <span
                class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
                data-testid="workspace-rules-detection-only-output-kind"
              >{{ outputSourceLabel(String(output.source_kind ?? '')) }}</span>
              <span
                class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
                data-testid="workspace-rules-detection-only-output-provenance"
              >{{ $t('views.WorkspaceRulesView.provenance_reported') }}</span>
              <span
                class="inline-flex items-center rounded-full bg-muted px-2 py-0.5 font-medium text-foreground"
                data-testid="workspace-rules-detection-only-output-label"
              >{{ $t('views.WorkspaceRulesView.detection_only_label') }}</span>
              <span>{{ output.author }}</span>
            </p>
            <p v-if="output.summary" class="mt-1 text-muted-foreground">{{ output.summary }}</p>
          </li>
        </ul>
      </BaseCard>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '@/lib/api/client'
import type { components } from '@/lib/api/client'
import PageHeader from '@/components/shared/PageHeader.vue'
import EmptyState from '@/components/shared/EmptyState.vue'
import ErrorAlert from '@/components/shared/ErrorAlert.vue'
import BaseCard from '@/components/ui/BaseCard.vue'
import Badge from '@/components/ui/Badge.vue'
import CardHeader from '@/components/ui/CardHeader.vue'
import CardSkeleton from '@/components/ui/CardSkeleton.vue'

type WorkspaceRulesResponse = components['schemas']['WorkspaceRulesResponse']

const { t } = useI18n()
const state = ref<WorkspaceRulesResponse | null>(null)
const loading = ref(false)
const unavailable = ref(false)

const DRIFT_KEYS: Record<string, string> = {
  in_sync: 'views.WorkspaceRulesView.drift_in_sync',
  source_changed: 'views.WorkspaceRulesView.drift_source_changed',
  compiled_stale: 'views.WorkspaceRulesView.drift_compiled_stale',
  source_missing: 'views.WorkspaceRulesView.drift_source_missing',
}

function driftLabel(driftState: string | undefined): string {
  return t(DRIFT_KEYS[driftState ?? ''] ?? 'views.WorkspaceRulesView.drift_compiled_stale')
}

function driftVariant(driftState: string | undefined): 'success' | 'warning' | 'danger' {
  if (driftState === 'in_sync') return 'success'
  if (driftState === 'compiled_stale') return 'danger'
  return 'warning'
}

function documentKey(document: Record<string, unknown>, index: number): string {
  const targetPath = typeof document.target_path === 'string' ? document.target_path : 'document'
  return `${targetPath}-${index}`
}

function outputKey(output: Record<string, unknown>, index: number): string {
  const sourceName = typeof output.source_name === 'string' ? output.source_name : 'output'
  return `${sourceName}-${index}`
}

const OUTPUT_SOURCE_KEYS: Record<string, string> = {
  in_harness_hook: 'views.WorkspaceRulesView.output_source_in_harness_hook',
  projected_rule_file: 'views.WorkspaceRulesView.output_source_projected_rule_file',
}

function outputSourceLabel(kind: string): string {
  return t(OUTPUT_SOURCE_KEYS[kind] ?? 'views.WorkspaceRulesView.output_source_unknown')
}

async function load(): Promise<void> {
  loading.value = true
  unavailable.value = false
  try {
    const { data, error } = await api.GET('/api/v1/workspace-rules')
    if (error || !data) {
      state.value = null
      unavailable.value = true
      return
    }
    state.value = data
  } catch {
    state.value = null
    unavailable.value = true
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>
