<template>
  <PageHeader
    :title="displayTitle"
    :subtitle="displaySubtitle"
    :tabs="tabs"
  >
    <template v-if="$slots.right" #right>
      <slot name="right" />
    </template>
  </PageHeader>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../shared/PageHeader.vue'
import type { Tab } from '../PageTabs.vue'

const props = defineProps<{
  title?: string
  subtitle?: string
}>()

const { t } = useI18n()
const displayTitle = computed(() => props.title ?? t('views.AgentsPageHeader.title'))
const displaySubtitle = computed(() => props.subtitle ?? t('views.AgentsPageHeader.subtitle'))

const tabs: Tab[] = [
  { label: t('views.AgentsPageHeader.tab_agents'), to: '/agents', dataTestId: 'agents-tab-agents' },
  { label: t('views.AgentsPageHeader.tab_snippets'), to: '/agents/snippets', dataTestId: 'agents-tab-snippets' },
]
</script>
