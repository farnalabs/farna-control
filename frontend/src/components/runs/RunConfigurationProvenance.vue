<template>
  <BaseCard
    v-if="provenance"
    padding="md"
    variant="muted"
    class="mb-4"
    data-testid="run-detail-configuration-provenance"
  >
    <CardHeader
      heading-level="h2"
      header-class="mb-0!"
      :title="$t('views.RunDetailView.configuration_provenance_heading')"
    />
    <p class="mt-1 mb-3 text-xs text-muted-foreground">
      {{ $t('views.RunDetailView.configuration_provenance_help') }}
    </p>
    <dl class="space-y-2 text-xs">
      <div v-if="provenance.profileTreeSha" class="flex flex-wrap items-center gap-2">
        <dt class="font-medium">{{ $t('views.RunDetailView.configuration_provenance_sha_label') }}</dt>
        <dd>
          <code
            data-testid="run-detail-configuration-provenance-sha"
            class="select-all break-all rounded bg-muted px-1.5 py-0.5 font-mono"
          >{{ provenance.profileTreeSha }}</code>
        </dd>
      </div>
      <div
        v-if="provenance.probe"
        data-testid="run-detail-configuration-provenance-probe"
        class="flex flex-wrap items-center gap-2"
      >
        <dt class="font-medium">{{ $t('views.RunDetailView.configuration_provenance_probe_label') }}</dt>
        <dd class="flex flex-wrap items-center gap-2">
          <span class="text-muted-foreground">{{ $t('views.RunDetailView.configuration_provenance_probe_status') }}:</span>
          <span class="rounded-full bg-muted px-2 py-0.5 font-medium">{{ provenance.probe.status }}</span>
          <span v-if="provenance.probe.method" class="text-muted-foreground">
            {{ $t('views.RunDetailView.configuration_provenance_probe_method') }}:
            <span class="font-mono">{{ provenance.probe.method }}</span>
          </span>
          <span v-if="provenance.probe.elapsedSeconds !== null" class="text-muted-foreground">
            {{ $t('views.RunDetailView.configuration_provenance_probe_elapsed') }}:
            {{ $t('views.RunDetailView.configuration_provenance_elapsed_seconds', { seconds: provenance.probe.elapsedSeconds }) }}
          </span>
          <span class="rounded-full bg-muted px-2 py-0.5 text-[10px] font-medium text-muted-foreground">
            {{ $t('views.RunDetailView.configuration_provenance_observed') }}
          </span>
        </dd>
      </div>
    </dl>
    <p class="mt-3 text-xs text-muted-foreground">
      {{ $t('views.RunDetailView.configuration_provenance_caveat') }}
    </p>
  </BaseCard>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import BaseCard from '../ui/BaseCard.vue'
import CardHeader from '../ui/CardHeader.vue'

/**
 * Read-only report of the configuration values a run's own last node output
 * carries: a generated agent-configuration tree digest (`profile_tree_sha`) and
 * a presence probe (`presence_probe`). The values are REPORTED BY THE RUN -
 * Farna Control did not verify them - so the block states that plainly and
 * never claims enforcement or verification. It is static content (never an
 * aria-live region) and renders nothing at all when neither field is valid:
 * an absent or malformed field is dropped, never shown as a placeholder.
 */
const props = defineProps<{ output: unknown }>()

interface PresenceProbeReport {
  status: string
  method: string | null
  elapsedSeconds: number | null
}

interface ConfigurationProvenance {
  profileTreeSha: string | null
  probe: PresenceProbeReport | null
}

const PROFILE_TREE_SHA_PATTERN = /^[0-9a-fA-F]{64}$/

/** A non-empty string, or null (never a fabricated fallback). */
function provenanceString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null
}

/** A finite, non-negative elapsed-seconds value rounded to milliseconds, or null. */
function provenanceElapsedSeconds(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null
  return Math.round(value * 1000) / 1000
}

/** Normalise the reported presence probe; null when it is not an object with a status. */
function normalizePresenceProbe(value: unknown): PresenceProbeReport | null {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return null
  const record = value as Record<string, unknown>
  const status = provenanceString(record.status)
  if (status === null) return null
  return {
    status,
    method: provenanceString(record.method),
    elapsedSeconds: provenanceElapsedSeconds(record.elapsed_seconds),
  }
}

const provenance = computed<ConfigurationProvenance | null>(() => {
  const output = props.output
  if (output === null || typeof output !== 'object' || Array.isArray(output)) return null
  const record = output as Record<string, unknown>
  const rawSha = record.profile_tree_sha
  const profileTreeSha = typeof rawSha === 'string' && PROFILE_TREE_SHA_PATTERN.test(rawSha) ? rawSha : null
  const probe = normalizePresenceProbe(record.presence_probe)
  if (profileTreeSha === null && probe === null) return null
  return { profileTreeSha, probe }
})
</script>
