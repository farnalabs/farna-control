<template>
  <section
    class="space-y-5"
    data-testid="run-agent-provenance"
    :aria-label="$t('components.RunAgentProvenance.region_label')"
  >
    <p class="text-xs text-muted-foreground" data-testid="run-agent-provenance-hint">
      {{ $t('components.RunAgentProvenance.hint') }}
    </p>

    <div data-testid="run-agent-provenance-pins">
      <h3 class="mb-1 flex flex-wrap items-center gap-2 text-sm font-semibold">
        <span>{{ $t('components.RunAgentProvenance.derived_title') }}</span>
        <span
          class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
          :class="fieldProvenanceBadgeClass('derived')"
          data-testid="run-agent-provenance-derived-badge"
          data-provenance-class="derived"
        >{{ $t('components.RunAgentProvenance.class_derived') }}</span>
      </h3>
      <p class="mb-3 text-xs text-muted-foreground">{{ $t('components.RunAgentProvenance.derived_hint') }}</p>

      <article
        v-for="pin in pins"
        :key="pin.node_id"
        class="space-y-3 rounded-lg border bg-muted/20 p-3"
        data-testid="run-agent-provenance-pin"
        data-provenance-class="derived"
      >
        <header class="min-w-0">
          <h4 class="text-sm font-medium break-words">
            <router-link
              v-if="canViewAgentVersion"
              :to="agentVersionLink(pin)"
              class="text-primary-text hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              data-testid="run-agent-provenance-agent-link"
              :aria-label="$t('components.RunAgentProvenance.agent_link_aria', { name: agentDisplayName(pin), version: versionAria(pin) })"
            >{{ agentDisplayName(pin) }}</router-link>
            <span v-else>{{ agentDisplayName(pin) }}</span>
            <span
              v-if="agentVersionLabel(pin)"
              class="ml-1 inline-block rounded bg-muted px-1 align-middle font-mono text-[10px] leading-relaxed text-muted-foreground"
              data-testid="run-agent-provenance-agent-version"
              :title="pin.agent_version_id"
            >{{ agentVersionLabel(pin) }}</span>
          </h4>
          <p class="mt-0.5 text-xs text-muted-foreground" data-testid="run-agent-provenance-node">
            {{ $t('components.RunAgentProvenance.node_label') }}: {{ nodeDisplay(pin.node_id) }}
          </p>
        </header>

        <dl class="grid grid-cols-1 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-2">
          <div v-if="pin.kind" data-testid="run-agent-provenance-kind">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.kind_label') }}</dt>
            <dd class="break-words text-muted-foreground">{{ pin.kind }}</dd>
          </div>
          <div v-if="pin.harness" data-testid="run-agent-provenance-harness">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.harness_label') }}</dt>
            <dd class="break-words text-muted-foreground">{{ pin.harness }}</dd>
          </div>
          <div v-if="pin.model_id || pin.model_class" data-testid="run-agent-provenance-model">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.model_label') }}</dt>
            <dd class="break-words text-muted-foreground">
              <span v-if="pin.model_id">{{ pin.model_id }}</span>
              <span v-if="pin.model_class" class="ml-1 text-muted-foreground/80">({{ pin.model_class }})</span>
            </dd>
          </div>
          <div v-if="pin.bootstrap_version_requirement || pin.bootstrap_target" data-testid="run-agent-provenance-bootstrapper">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.bootstrapper_label') }}</dt>
            <dd class="break-words text-muted-foreground">
              <span v-if="pin.bootstrap_version_requirement">{{ pin.bootstrap_version_requirement }}</span>
              <span v-if="pin.bootstrap_target">{{ $t('components.RunAgentProvenance.bootstrap_target_label') }}: {{ pin.bootstrap_target }}</span>
            </dd>
          </div>
          <div data-testid="run-agent-provenance-resolved-digest">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.resolved_digest_label') }}</dt>
            <dd class="break-words font-mono text-muted-foreground" :title="pin.resolved_digest || undefined">{{ shortDigest(pin.resolved_digest) }}</dd>
          </div>
          <div data-testid="run-agent-provenance-bundle-digest">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.bundle_digest_label') }}</dt>
            <dd class="break-words font-mono text-muted-foreground" :title="pin.bundle_digest || undefined">{{ shortDigest(pin.bundle_digest) }}</dd>
          </div>
          <div data-testid="run-agent-provenance-agent-version-id">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.agent_version_id_label') }}</dt>
            <dd class="break-all font-mono text-muted-foreground">{{ pin.agent_version_id }}</dd>
          </div>
          <div v-if="pin.parent_version_id" data-testid="run-agent-provenance-parent">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.parent_label') }}</dt>
            <dd class="break-all font-mono text-muted-foreground">{{ pin.parent_version_id }}</dd>
          </div>
          <div v-if="pin.environment_profile_id" data-testid="run-agent-provenance-environment-profile">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.environment_profile_label') }}</dt>
            <dd class="break-words text-muted-foreground">
              <span class="font-mono">{{ pin.environment_profile_id }}</span>
              <span v-if="pin.environment_profile_scope_source" class="ml-1">({{ pin.environment_profile_scope_source }})</span>
              <span v-if="pin.environment_profile_runtime_digest" class="ml-1 font-mono" :title="pin.environment_profile_runtime_digest">{{ shortDigest(pin.environment_profile_runtime_digest) }}</span>
            </dd>
          </div>
          <div v-if="pin.capabilities && pin.capabilities.length > 0" data-testid="run-agent-provenance-capabilities">
            <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.capabilities_label') }}</dt>
            <dd class="flex flex-wrap gap-1 text-muted-foreground">
              <span v-for="cap in pin.capabilities" :key="cap" class="inline-block rounded bg-muted px-1 font-mono text-[10px]">{{ cap }}</span>
            </dd>
          </div>
        </dl>

        <div v-if="pin.snippets && pin.snippets.length > 0" data-testid="run-agent-provenance-snippets">
          <p class="text-xs font-medium text-foreground">{{ $t('components.RunAgentProvenance.snippets_label') }}</p>
          <ul class="mt-1 space-y-1 text-xs text-muted-foreground">
            <li v-for="(snippet, idx) in pin.snippets" :key="`${snippet.snippet_version_id || snippet.target_key || idx}`" data-testid="run-agent-provenance-snippet" class="break-words">
              <span class="font-mono">{{ snippet.slug || snippet.target_key || snippet.snippet_id || '—' }}</span>
              <span v-if="snippet.target_key && snippet.slug" class="ml-1">({{ snippet.target_key }})</span>
              <span v-if="snippet.snippet_version_id" class="ml-1 font-mono">[{{ snippet.snippet_version_id }}]</span>
              <span v-if="snippet.body_sha256" class="ml-1 font-mono" :title="snippet.body_sha256">{{ shortDigest(snippet.body_sha256, 8) }}</span>
            </li>
          </ul>
        </div>

        <div v-if="pin.files && pin.files.length > 0" data-testid="run-agent-provenance-files">
          <p class="text-xs font-medium text-foreground">{{ $t('components.RunAgentProvenance.files_label') }}</p>
          <ul class="mt-1 space-y-1 text-xs text-muted-foreground">
            <li v-for="file in pin.files" :key="`${file.path || ''}-${file.sha256 || ''}`" data-testid="run-agent-provenance-file" class="break-words">
              <span class="font-mono">{{ file.path || '—' }}</span>
              <span v-if="file.sha256" class="ml-1 font-mono" :title="file.sha256">{{ shortDigest(file.sha256, 8) }}</span>
            </li>
          </ul>
        </div>

        <div v-if="pin.mcp_servers && pin.mcp_servers.length > 0" data-testid="run-agent-provenance-mcp">
          <p class="text-xs font-medium text-foreground">{{ $t('components.RunAgentProvenance.mcp_label') }}</p>
          <ul class="mt-1 space-y-1 text-xs text-muted-foreground">
            <li v-for="server in pin.mcp_servers" :key="`${server.mcp_server_id || ''}-${server.tools_hash || ''}`" data-testid="run-agent-provenance-mcp-server" class="break-words">
              <span class="font-mono">{{ server.mcp_server_id || '—' }}</span>
              <span v-if="server.tools_hash" class="ml-1 font-mono" :title="server.tools_hash">{{ shortDigest(server.tools_hash, 8) }}</span>
              <span v-if="server.allowed_tools && server.allowed_tools.length > 0" class="ml-1">{{ server.allowed_tools.join(', ') }}</span>
            </li>
          </ul>
        </div>
      </article>
    </div>

    <div data-testid="run-agent-provenance-observed" data-provenance-class="observed">
      <h3 class="mb-1 flex flex-wrap items-center gap-2 text-sm font-semibold">
        <span>{{ $t('components.RunAgentProvenance.observed_title') }}</span>
        <span
          class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
          :class="fieldProvenanceBadgeClass('observed')"
          data-testid="run-agent-provenance-observed-badge"
          data-provenance-class="observed"
        >{{ $t('components.RunAgentProvenance.class_observed') }}</span>
      </h3>
      <p class="mb-2 text-xs text-muted-foreground">{{ $t('components.RunAgentProvenance.observed_hint') }}</p>
      <dl class="grid grid-cols-1 gap-x-4 gap-y-1.5 text-xs sm:grid-cols-2">
        <div data-testid="run-agent-provenance-run-status" aria-live="polite">
          <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.observed_status_label') }}</dt>
          <dd class="break-words text-muted-foreground">{{ observed.run_status || $t('components.RunAgentProvenance.not_recorded') }}</dd>
        </div>
        <div v-if="observed.error_code" data-testid="run-agent-provenance-observed-error-code">
          <dt class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.observed_error_code_label') }}</dt>
          <dd class="break-words font-mono text-muted-foreground">{{ observed.error_code }}</dd>
        </div>
      </dl>

      <div
        v-if="bootstrapFailure"
        class="mt-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs"
        data-testid="run-agent-provenance-bootstrap-failure"
      >
        <p class="font-medium text-foreground">{{ $t('components.RunAgentProvenance.bootstrap_failure_title') }}</p>
        <p class="mt-1 break-words">
          <span class="text-muted-foreground">{{ $t('components.RunAgentProvenance.bootstrap_code_label') }}:</span>
          <code data-testid="run-agent-provenance-bootstrap-code" class="font-mono text-destructive-text">{{ bootstrapFailure.code }}</code>
        </p>
        <p v-if="bootstrapFailure.stage" class="mt-0.5 break-words" data-testid="run-agent-provenance-bootstrap-stage">
          {{ $t('components.RunAgentProvenance.bootstrap_stage_label') }}: {{ stageLabel(bootstrapFailure.stage) }}
        </p>
      </div>
      <p v-else class="mt-2 text-xs text-muted-foreground" data-testid="run-agent-provenance-bootstrap-none">
        {{ $t('components.RunAgentProvenance.bootstrap_none') }}
      </p>

      <div v-if="exitCodes.length > 0" class="mt-2" data-testid="run-agent-provenance-exit-codes">
        <p class="text-xs font-medium text-foreground">{{ $t('components.RunAgentProvenance.exit_codes_label') }}</p>
        <dl class="mt-1 space-y-0.5 text-xs">
          <div v-for="exit in exitCodes" :key="exit.node_id" class="flex flex-wrap items-center gap-2" data-testid="run-agent-provenance-exit-code">
            <dt class="text-muted-foreground">{{ nodeDisplay(exit.node_id) }}</dt>
            <dd class="font-mono text-foreground">{{ exit.exit_code }}</dd>
          </div>
        </dl>
      </div>
      <p v-else class="mt-2 text-xs text-muted-foreground" data-testid="run-agent-provenance-exit-none">
        {{ $t('components.RunAgentProvenance.exit_code_none') }}
      </p>
    </div>

    <div data-testid="run-agent-provenance-reported" data-provenance-class="reported">
      <h3 class="mb-1 flex flex-wrap items-center gap-2 text-sm font-semibold">
        <span>{{ $t('components.RunAgentProvenance.reported_title') }}</span>
        <span
          class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
          :class="fieldProvenanceBadgeClass('reported')"
          data-testid="run-agent-provenance-reported-badge"
          data-provenance-class="reported"
        >{{ $t('components.RunAgentProvenance.class_reported') }}</span>
      </h3>
      <p class="mb-2 text-xs text-muted-foreground">{{ $t('components.RunAgentProvenance.reported_hint') }}</p>
      <ul v-if="reportedOutputs.length > 0" class="space-y-2 text-xs">
        <li
          v-for="output in reportedOutputs"
          :key="output.node_id"
          class="rounded-md border bg-muted/20 px-3 py-2"
          data-testid="run-agent-provenance-reported-output"
        >
          <p class="font-medium text-foreground">{{ nodeDisplay(output.node_id) }}</p>
          <p v-if="output.status" class="mt-0.5 text-muted-foreground">
            {{ $t('components.RunAgentProvenance.reported_output_status') }}: {{ output.status }}
          </p>
          <p v-if="output.summary" class="mt-0.5 break-words text-muted-foreground">
            {{ $t('components.RunAgentProvenance.reported_output_summary') }}: {{ output.summary }}
          </p>
          <p v-if="output.pr_url" class="mt-0.5 break-words text-muted-foreground">
            {{ $t('components.RunAgentProvenance.reported_output_pr') }}:
            <a
              v-if="safeExternalUrl(output.pr_url) !== null"
              :href="output.pr_url"
              target="_blank"
              rel="noopener noreferrer"
              class="text-primary-text underline break-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              data-testid="run-agent-provenance-pr-link"
              :aria-label="$t('components.RunAgentProvenance.open_pr_aria')"
            >{{ output.pr_url }}</a>
            <span v-else class="break-all">{{ output.pr_url }}</span>
          </p>
        </li>
      </ul>
      <p v-else class="text-xs text-muted-foreground" data-testid="run-agent-provenance-reported-none">
        {{ $t('components.RunAgentProvenance.reported_none') }}
      </p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { shortId } from '../../utils/format'
import { fieldProvenanceBadgeClass } from '../../lib/fieldProvenance'
import { safeExternalUrl } from '../../lib/safeUrl'
import {
  agentDisplayName,
  agentVersionLabel,
  agentVersionLink,
  isKnownBootstrapStage,
  shortDigest,
  type AgentBootstrapFailure,
  type AgentObservedExit,
  type AgentPinProvenance,
  type AgentProvenanceObserved,
  type AgentProvenanceReported,
  type AgentReportedOutput,
  type RunAgentProvenance,
} from './agentProvenance'

const props = withDefaults(defineProps<{
  provenance: RunAgentProvenance
  nodeLabels?: Record<string, string>
  canViewAgentVersion?: boolean
}>(), { canViewAgentVersion: false })

const { t } = useI18n()

const pins = computed<AgentPinProvenance[]>(() => props.provenance.pins ?? [])
const observed = computed<AgentProvenanceObserved>(() => props.provenance.observed ?? { provenance_class: 'observed' })
const reported = computed<AgentProvenanceReported>(() => props.provenance.reported ?? { provenance_class: 'reported', author: 'agent' })
const bootstrapFailure = computed<AgentBootstrapFailure | null>(() => observed.value.bootstrap_failure ?? null)
const exitCodes = computed<AgentObservedExit[]>(() => observed.value.exit_codes ?? [])
const reportedOutputs = computed<AgentReportedOutput[]>(() => reported.value.outputs ?? [])

function nodeDisplay(nodeId: string): string {
  return props.nodeLabels?.[nodeId] || shortId(nodeId)
}

function versionAria(pin: AgentPinProvenance): string {
  return agentVersionLabel(pin) || pin.agent_version_id
}

function stageLabel(stage: string): string {
  if (isKnownBootstrapStage(stage)) {
    return t(`components.RunAgentProvenance.stage_${stage}`)
  }
  return stage
}
</script>
