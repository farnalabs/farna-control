<template>
  <div class="page-wide py-8">
    <AgentsPageHeader />
    <div class="mt-6" data-testid="agents-list-placeholder">
      <EmptyState
        :title="$t('views.AgentsListView.placeholder_title')"
        :description="$t('views.AgentsListView.placeholder_description')"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import AgentsPageHeader from '../../components/agents/AgentsPageHeader.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
</script>
