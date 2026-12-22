<template>
  <div class="space-y-2" data-testid="run-binding-snapshot">
    <p class="text-xs text-muted-foreground">{{ $t('components.RunBindingSnapshot.hint') }}</p>
    <div
      v-if="snapshot.snapshot_identity"
      class="rounded-lg border bg-muted/30 px-3 py-2 text-xs"
      data-testid="run-binding-snapshot-identity"
    >
      <p data-testid="run-binding-snapshot-digest">
        <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.snapshot_identity') }}:</span>
        <span class="font-mono break-all">{{ snapshot.snapshot_identity.snapshot_digest }}</span>
      </p>
      <p v-if="snapshot.snapshot_identity.minted_at" data-testid="run-binding-snapshot-minted-at">
        <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.minted_at') }}:</span>
        {{ snapshot.snapshot_identity.minted_at }}
      </p>
    </div>
    <dl class="space-y-2">
      <div
        v-for="slot in snapshot.slots"
        :key="slot.slot"
        class="rounded-lg border bg-muted/30 px-3 py-2 text-sm"
        data-testid="run-binding-snapshot-slot"
        :data-slot="slot.slot"
      >
        <dt class="font-mono text-xs break-all text-muted-foreground">{{ slot.slot }}</dt>
        <dd class="mt-1 space-y-1 text-xs">
          <p data-testid="run-binding-snapshot-adapter">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.adapter') }}:</span>
            {{ slot.adapter_identifier }} v{{ slot.adapter_version }}
          </p>
          <p v-if="slot.resolved_capabilities.length > 0" data-testid="run-binding-snapshot-capabilities">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.capabilities') }}:</span>
            {{ slot.resolved_capabilities.join(', ') }}
          </p>
          <p v-if="slot.capability_deltas.length > 0" data-testid="run-binding-snapshot-deltas">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.deltas') }}:</span>
            {{ deltaText(slot) }}
          </p>
          <p v-if="slot.model_requested_classes.length > 0" data-testid="run-binding-snapshot-model-classes">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.model_requested_classes') }}:</span>
            {{ slot.model_requested_classes.join(', ') }}
          </p>
          <p v-if="slot.model_requested_identities.length > 0" data-testid="run-binding-snapshot-model-requested">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.model_requested_identities') }}:</span>
            {{ slot.model_requested_identities.join(', ') }}
          </p>
          <p v-if="slot.model_served_identities.length > 0" data-testid="run-binding-snapshot-model-served">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.model_served_identities') }}:</span>
            {{ slot.model_served_identities.join(', ') }}
          </p>
          <p v-if="slot.model_identity_origins.length > 0" data-testid="run-binding-snapshot-model-origins">
            <span class="text-muted-foreground">{{ $t('components.RunBindingSnapshot.model_origins') }}:</span>
            {{ slot.model_identity_origins.join(', ') }}
          </p>
          <details v-if="Object.keys(slot.binding_config).length > 0" class="mt-1" data-testid="run-binding-snapshot-config-disclosure">
            <summary class="cursor-pointer text-muted-foreground">{{ $t('components.RunBindingSnapshot.config') }}</summary>
            <pre
              class="mt-1 overflow-x-auto whitespace-pre-wrap break-words rounded bg-muted/40 p-2 font-mono text-[11px]"
              data-testid="run-binding-snapshot-config"
            >{{ formatConfig(slot) }}</pre>
          </details>
        </dd>
      </div>
    </dl>
    <div v-if="provenanceRecords.length > 0" class="space-y-1" data-testid="run-binding-snapshot-provenance">
      <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.RunBindingSnapshot.provenance') }}</h4>
      <RunFieldProvenance :records="provenanceRecords" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { components } from '@/lib/api/schema'
import type { FieldProvenanceRecord } from '../../lib/fieldProvenance'
import RunFieldProvenance from './RunFieldProvenance.vue'

type BindingSnapshot = components['schemas']['BindingSnapshotResponse']
type BindingSnapshotSlot = components['schemas']['BindingSnapshotSlotResponse']

const props = defineProps<{
  snapshot: BindingSnapshot
}>()

type RawProvenance = Record<string, string>

function toProvenanceRecord(field: string, raw: RawProvenance): FieldProvenanceRecord | null {
  const provenanceClass = raw.provenance_class
  if (!provenanceClass) return null
  return {
    field,
    provenance_class: provenanceClass as FieldProvenanceRecord['provenance_class'],
    method: raw.method ?? null,
    author: raw.author ?? null,
    reason: raw.reason ?? null,
  }
}

const provenanceRecords = computed<FieldProvenanceRecord[]>(() => {
  const records: FieldProvenanceRecord[] = []
  for (const [field, provenance] of Object.entries(props.snapshot.snapshot_identity_provenance ?? {})) {
    const record = toProvenanceRecord(`snapshot_identity.${field}`, provenance)
    if (record) records.push(record)
  }
  for (const slot of props.snapshot.slots) {
    // Only the model_endpoint slot carries real model identity provenance; the
    // other slots' structural placeholder entries are contract noise here.
    if (slot.slot !== 'model_endpoint') continue
    for (const [field, provenance] of Object.entries(slot.model_identity_provenance ?? {})) {
      const record = toProvenanceRecord(`${slot.slot}.${field}`, provenance)
      if (record) records.push(record)
    }
  }
  return records
})

function deltaText(slot: BindingSnapshotSlot): string {
  return slot.capability_deltas.map(delta => delta.capability).join(', ')
}

function formatConfig(slot: BindingSnapshotSlot): string {
  return JSON.stringify(slot.binding_config, null, 2)
}
</script>
