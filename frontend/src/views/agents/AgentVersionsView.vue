<template>
  <div class="page-wide py-8">
    <BackLink
      to="/agents"
      :label="$t('views.AgentVersionsView.back_to_agents')"
      class="mb-2"
      data-testid="agent-versions-back-link"
    />
    <PageHeader
      :title="$t('views.AgentVersionsView.title')"
      :subtitle="$t('views.AgentVersionsView.subtitle')"
    />
    <div class="mt-6" data-testid="agent-versions-placeholder">
      <EmptyState
        :title="$t('views.AgentVersionsView.placeholder_title')"
        :description="$t('views.AgentVersionsView.placeholder_description')"
      />
    </div>
  </div>
</template>

<script setup lang="ts">
import BackLink from '../../components/BackLink.vue'
import EmptyState from '../../components/shared/EmptyState.vue'
import PageHeader from '../../components/shared/PageHeader.vue'
</script>
