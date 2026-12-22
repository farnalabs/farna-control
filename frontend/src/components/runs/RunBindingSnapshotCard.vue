<template>
  <BaseCard padding="lg">
    <CardHeader heading-level="h2" :title="$t('components.RunBindingSnapshot.title')" />
    <RunBindingSnapshot :snapshot="snapshot" />
  </BaseCard>
</template>

<script setup lang="ts">
import type { components } from '@/lib/api/schema'
import BaseCard from '../ui/BaseCard.vue'
import CardHeader from '../ui/CardHeader.vue'
import RunBindingSnapshot from './RunBindingSnapshot.vue'

type BindingSnapshot = components['schemas']['BindingSnapshotResponse']

defineProps<{
  snapshot: BindingSnapshot
}>()
</script>
