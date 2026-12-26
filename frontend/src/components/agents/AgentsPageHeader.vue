<template>
  <PageHeader
    :title="$t('views.AgentsPageHeader.title')"
    :subtitle="$t('views.AgentsPageHeader.subtitle')"
    :tabs="tabs"
    :title-as="titleAs"
  />
</template>

<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import PageHeader from '../shared/PageHeader.vue'
import type { Tab } from '../PageTabs.vue'

withDefaults(defineProps<{ titleAs?: 'h1' | 'p' }>(), { titleAs: 'h1' })

const { t } = useI18n()

const tabs: Tab[] = [
  { label: t('views.AgentsPageHeader.tab_agents'), to: '/agents', dataTestId: 'agents-tab-agents' },
  { label: t('views.AgentsPageHeader.tab_snippets'), to: '/agents/snippets', dataTestId: 'agents-tab-snippets' },
]
</script>
