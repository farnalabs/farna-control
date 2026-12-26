<template>
  <div class="page-wide py-8">
    <AgentsPageHeader />
    <div class="mt-6" data-testid="agent-snippets-placeholder">
      <EmptyState
        :title="$t('views.AgentSnippetsView.placeholder_title')"
        :description="$t('views.AgentSnippetsView.placeholder_description')"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import AgentsPageHeader from '../../components/agents/AgentsPageHeader.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
</script>
