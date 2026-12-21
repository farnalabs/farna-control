<template>
  <div class="space-y-2" data-testid="run-binding-snapshot">
    <p class="text-xs text-muted-foreground">{{ $t('components.RunBindingSnapshot.hint') }}</p>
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
  </div>
</template>

<script setup lang="ts">
import type { components } from '@/lib/api/schema'

type BindingSnapshot = components['schemas']['BindingSnapshotResponse']
type BindingSnapshotSlot = components['schemas']['BindingSnapshotSlotResponse']

defineProps<{
  snapshot: BindingSnapshot
}>()

function deltaText(slot: BindingSnapshotSlot): string {
  return slot.capability_deltas.map(delta => delta.capability).join(', ')
}

function formatConfig(slot: BindingSnapshotSlot): string {
  return JSON.stringify(slot.binding_config, null, 2)
}
</script>
