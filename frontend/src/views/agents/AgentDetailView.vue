<template>
  <div class="page-wide py-8">
    <BackLink
      to="/agents"
      :label="$t('views.AgentDetailView.back_to_agents')"
      class="mb-2"
      data-testid="agent-detail-back-link"
    />
    <PageHeader
      :title="$t('views.AgentDetailView.title')"
      :subtitle="$t('views.AgentDetailView.subtitle')"
    />
    <div class="mt-6" data-testid="agent-detail-placeholder">
      <EmptyState
        :title="$t('views.AgentDetailView.placeholder_title')"
        :description="$t('views.AgentDetailView.placeholder_description')"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import BackLink from '../../components/BackLink.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
import PageHeader from '../../components/shared/PageHeader.vue'
</script>
