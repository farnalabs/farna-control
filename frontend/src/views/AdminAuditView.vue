<template>
  <FeatureGate feature-name="audit_viewer" show-disabled>

    <div class="page-wide">
    <PageHeader :title="$t('views.AdminAuditView.audit_log')" :subtitle="$t('views.AdminAuditView.tamper_evident_event_trail')">
      <template v-if="auditSource === 'org'" #right>
      <div class="flex w-full flex-wrap items-center gap-2 sm:w-auto sm:flex-nowrap">
        <Button
          variant="secondary"
          :disabled="verifying"
          data-testid="admin-audit-verify-chain"
          @click="verifyChain"
        >
          {{ verifying ? $t('views.AdminAuditView.verifying') : $t('views.AdminAuditView.verify_chain') }}
        </Button>
        <Button
          variant="secondary"
          :disabled="exporting"
          data-testid="admin-audit-export-csv"
          @click="exportCsv"
        >
          {{ exporting ? $t('views.AdminAuditView.exporting') : $t('views.AdminAuditView.export_csv') }}
        </Button>
        <Button
          variant="secondary"
          :disabled="exportingJsonl"
          data-testid="admin-audit-export-jsonl"
          @click="exportJsonl"
        >
          {{ exportingJsonl ? $t('views.AdminAuditView.exporting') : $t('views.AdminAuditView.export_jsonl') }}
        </Button>
      </div>
      </template>
    </PageHeader>

    <!-- StateTabs composes these stable tab test IDs from testid-prefix:
         :data-testid="'admin-audit-tab-org'" and :data-testid="'admin-audit-tab-system'". -->
    <StateTabs
      v-if="isSystemAdmin"
      :ariaLabel="$t('views.AdminAuditView.audit_source_group')"
      :model-value="auditSource"
      :tabs="auditSourceTabs"
      class="mb-4 flex-wrap"
      data-testid="admin-audit-source-tabs"
      id-prefix="admin-audit-tab"
      panel-id-prefix="admin-audit-source"
      testid-prefix="admin-audit-tab"
      @update:model-value="onAuditSourceSelected"
    />

    <div
      v-if="auditSource === 'org'"
      id="admin-audit-source-org"
      :role="isSystemAdmin ? 'tabpanel' : undefined"
      :aria-labelledby="isSystemAdmin ? 'admin-audit-tab-org' : undefined"
      class="space-y-4"
    >
    <BaseCard padding="md" data-testid="admin-audit-chain-health">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h3 class="text-sm font-semibold">{{ $t('views.AdminAuditView.chain_health_title') }}</h3>
        <span
          v-if="chainHealth"
          class="text-sm font-medium"
          data-testid="admin-audit-chain-health-status"
          aria-live="polite"
        >
          {{ $t(statusLabelKey(chainHealth.status)) }}
        </span>
      </div>
      <p
        v-if="chainHealthLoading"
        class="mt-2 text-sm text-muted-foreground"
        data-testid="admin-audit-chain-health-loading"
        aria-live="polite"
      >
        {{ $t('views.AdminAuditView.chain_health_loading') }}
      </p>
      <ErrorAlert
        v-else-if="chainHealthError"
        class="mt-3"
        :message="chainHealthError"
        :on-retry="loadChainHealth"
        data-testid="admin-audit-chain-health-error"
      />
      <dl v-else-if="chainHealth" class="mt-3 grid grid-cols-1 gap-2 text-sm sm:grid-cols-2">
        <div>
          <dt class="text-muted-foreground">{{ $t('views.AdminAuditView.chain_health_last_verified') }}</dt>
          <dd data-testid="admin-audit-chain-health-last-verified">
            {{ chainHealth.last_verified_at ? formatTimestamp(chainHealth.last_verified_at) : $t('views.AdminAuditView.chain_health_not_available') }}
          </dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ $t('views.AdminAuditView.chain_health_last_event') }}</dt>
          <dd data-testid="admin-audit-chain-health-last-event">{{ formatTimestamp(chainHealth.last_event_at) }}</dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ $t('views.AdminAuditView.chain_health_continuous_since') }}</dt>
          <dd data-testid="admin-audit-chain-health-continuous-since">
            {{ chainHealth.continuous_since ? formatTimestamp(chainHealth.continuous_since) : $t('views.AdminAuditView.chain_health_not_available') }}
          </dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ $t('views.AdminAuditView.chain_health_detected_gap') }}</dt>
          <dd data-testid="admin-audit-chain-health-gap">
            {{ chainGapLabel(chainHealth) }}
          </dd>
        </div>
      </dl>
      <p v-else class="mt-2 text-sm text-muted-foreground">
        {{ $t('views.AdminAuditView.chain_health_not_available') }}
      </p>
    </BaseCard>

    <Notice v-if="chainResult" :variant="chainResult.valid ? 'success' : (chainResult.inconclusive ? 'warning' : 'danger')" :icon="false" padding="none" live="polite" class="px-4 py-3 text-sm" data-testid="admin-audit-chain-result">
      <strong>{{ chainResult.valid ? $t('views.AdminAuditView.chain_valid') : (chainResult.inconclusive ? $t('views.AdminAuditView.chain_inconclusive') : $t('views.AdminAuditView.chain_broken')) }}</strong>
      <span v-if="chainResult.checked_events" class="ml-2">— {{ $t('views.AdminAuditView.events_verified', { count: chainResult.checked_events }) }}</span>
      <span v-if="chainResult.error" class="ml-2">— {{ chainResult.error }}</span>
    </Notice>

    <BaseCard padding="md">
      <FilterBar
        :filters="[
          { key: 'event_type', label: $t('views.AdminAuditView.event_type'), options: [
            { value: 'pipeline.created', label: $t('views.AdminAuditView.opt_pipeline_created') },
            { value: 'pipeline.updated', label: $t('views.AdminAuditView.opt_pipeline_updated') },
            { value: 'pipeline.deleted', label: $t('views.AdminAuditView.opt_pipeline_deleted') },
            { value: 'run.started', label: $t('views.AdminAuditView.opt_run_started') },
            { value: 'run.completed', label: $t('views.AdminAuditView.opt_run_completed') },
            { value: 'run.failed', label: $t('views.AdminAuditView.opt_run_failed') },
            { value: 'run.cancelled', label: $t('views.AdminAuditView.opt_run_cancelled') },
            { value: 'user.created', label: $t('views.AdminAuditView.opt_user_created') },
            { value: 'user.updated', label: $t('views.AdminAuditView.opt_user_updated') },
            { value: 'user.deactivated', label: $t('views.AdminAuditView.opt_user_deactivated') },
            { value: 'user.activated', label: $t('views.AdminAuditView.opt_user_activated') },
            { value: 'team.created', label: $t('views.AdminAuditView.opt_team_created') },
            { value: 'team.updated', label: $t('views.AdminAuditView.opt_team_updated') },
            { value: 'team.deleted', label: $t('views.AdminAuditView.opt_team_deleted') },
            { value: 'schema.created', label: $t('views.AdminAuditView.opt_schema_created') },
            { value: 'schema.updated', label: $t('views.AdminAuditView.opt_schema_updated') },
            { value: 'schema.deleted', label: $t('views.AdminAuditView.opt_schema_deleted') },
            { value: 'connector.created', label: $t('views.AdminAuditView.opt_connector_created') },
            { value: 'connector.updated', label: $t('views.AdminAuditView.opt_connector_updated') },
            { value: 'connector.deleted', label: $t('views.AdminAuditView.opt_connector_deleted') },
            { value: 'model_backend.created', label: $t('views.AdminAuditView.opt_model_backend_created') },
            { value: 'model_backend.updated', label: $t('views.AdminAuditView.opt_model_backend_updated') },
            { value: 'model_backend.deleted', label: $t('views.AdminAuditView.opt_model_backend_deleted') },
            { value: 'sso_provider.created', label: $t('views.AdminAuditView.opt_sso_provider_created') },
            { value: 'sso_provider.updated', label: $t('views.AdminAuditView.opt_sso_provider_updated') },
            { value: 'sso_provider.deleted', label: $t('views.AdminAuditView.opt_sso_provider_deleted') },
            { value: 'sso_provider.toggled', label: $t('views.AdminAuditView.opt_sso_provider_toggled') },
            { value: 'settings.updated', label: $t('views.AdminAuditView.opt_settings_updated') },
            { value: 'api_key.created', label: $t('views.AdminAuditView.opt_api_key_created') },
            { value: 'api_key.deleted', label: $t('views.AdminAuditView.opt_api_key_deleted') },
            { value: 'export.csv', label: $t('views.AdminAuditView.opt_export_csv') },
          ]},
        ]"
        :filter-values="{ event_type: filterEventType }"
        @update:filter="(key, value) => { if (key === 'event_type') filterEventType = value }"
      >
        <template #after>
          <SearchInput
            v-model="filterActor"
            :aria-label="$t('views.AdminAuditView.actor_id')"
            :placeholder="$t('views.AdminAuditView.actor_id')"
            class="w-full"
            data-testid="admin-audit-actor"
          />
          <Field
            id="adminauditview-field-from"
            :label="$t('views.AdminAuditView.from')"
            label-class="mb-1 block text-xs font-medium text-muted-foreground"
          >
            <Input
              v-model="filterDateFrom"
              type="date"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="admin-audit-date-from"
            />
          </Field>
        </template>
        <Field
          id="adminauditview-field-2"
          :label="$t('views.AdminAuditView.to')"
          label-class="mb-1 block text-xs font-medium text-muted-foreground"
        >
          <Input
            v-model="filterDateTo"
            type="date"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
            data-testid="admin-audit-date-to"
          />
        </Field>
        <div>
          <span class="mb-1 block text-xs font-medium text-muted-foreground">{{ $t('views.AdminAuditView.target_type') }}</span>
          <Select
  :aria-label="$t('views.AdminAuditView.target_type')"
  v-model="filterTargetType"
  :placeholder="$t('views.AdminAuditView.target_type')"
  data-testid="admin-audit-target-type"
  class="w-full"
  :options="[{ value: '__all__', label: $t('views.AdminAuditView.all_targets') }, { value: 'pipeline', label: $t('views.AdminAuditView.optgroup_pipeline') }, { value: 'run', label: $t('views.AdminAuditView.optgroup_run') }, { value: 'user', label: $t('views.AdminAuditView.optgroup_user') }, { value: 'team', label: $t('views.AdminAuditView.optgroup_team') }, { value: 'schema', label: $t('views.AdminAuditView.optgroup_schema') }, { value: 'connector', label: $t('views.AdminAuditView.optgroup_connector') }, { value: 'model_backend', label: $t('views.AdminAuditView.optgroup_model_backend') }, { value: 'sso_provider', label: $t('views.AdminAuditView.optgroup_sso_provider') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
        </div>
      </FilterBar>
      <div class="mt-3 flex items-center gap-2">
        <Button
          variant="secondary"
          data-testid="admin-audit-reset"
          @click="resetFilters"
        >
          {{ $t('views.AdminAuditView.reset') }}
        </Button>
        <span v-if="total > 0" class="ml-auto text-sm text-muted-foreground">
          {{ $t('views.AdminAuditView.events_count', { count: total }, total) }}
        </span>
      </div>
    </BaseCard>

    <!-- STATE-2: an export failure is reported in place, above the table it
         does not belong to, so the event list stays visible and its Retry
         re-runs the export rather than reloading the list. -->
    <ErrorAlert
      v-if="exportFailure"
      class="mt-4"
      :message="exportFailure.message"
      :on-retry="exportFailure.retry"
      data-testid="admin-audit-export-error"
    />

    <!-- VIS-3 / STATE-3 (ux-conformance): the column layout is known before
         the first row arrives, so the loading placeholder is the shared
         determinate table skeleton, not a bespoke copy of one. -->
    <TableSkeleton
      v-if="loading"
      :columns="6"
      :rows="8"
      :aria-label="$t('common.loading')"
    />

    <ErrorAlert v-else-if="error" :message="error" :on-retry="loadEvents" />

    <EmptyState
      v-else-if="events.length === 0"
      :title="$t('views.AdminAuditView.no_audit_events_found')"
      :description="$t('views.AdminAuditView.try_adjusting_filters')"
    />

    <template v-else>
      <div class="table-wrapper">
        <table class="w-full">
          <thead>
            <tr>
              <th class="table-header">{{ $t('views.AdminAuditView.timestamp') }}</th>
              <th class="table-header">{{ $t('views.AdminAuditView.event_type') }}</th>
              <th class="table-header">{{ $t('views.AdminAuditView.actor') }}</th>
              <th class="table-header">{{ $t('views.AdminAuditView.target') }}</th>
              <th class="table-header">{{ $t('views.AdminAuditView.summary') }}</th>
              <th class="w-8 table-header" />
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <template v-for="event in events" :key="event.id">
            <tr
              class="cursor-pointer transition-colors hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
              :data-testid="'admin-audit-event-row-' + event.id"
              tabindex="0"
              @click="toggleExpand(event.id)"
              @keydown.enter="toggleExpand(event.id)"
              @keydown.space.prevent="toggleExpand(event.id)"
            >
              <td class="table-cell whitespace-nowrap">
                {{ formatTimestamp(event.created_at) }}
              </td>
              <td class="table-cell">
                <span :class="badgeClass(event.event_type)">
                  {{ event.event_type }}
                </span>
              </td>
              <td class="table-cell font-mono">
                {{ formatActor(event) }}
              </td>
              <td class="table-cell">
                <span v-if="event.resource_type" class="text-muted-foreground">
                  {{ event.resource_type }}
                </span>
                <span v-if="event.resource_id" class="ml-1 font-mono text-xs text-muted-foreground">
                  / {{ shortId(event.resource_id) }}
                </span>
                <span v-else class="text-muted-foreground">&mdash;</span>
              </td>
              <td class="table-cell max-w-xs truncate text-muted-foreground" v-tooltip.top="{ value: summarize(event), showDelay: 300 }">{{ summarize(event) }}</td>
              <td class="table-cell text-xs text-muted-foreground">
                <Disclosure
                  :open="expandedId === event.id"
                  :controls="'admin-audit-event-detail-' + event.id"
                  chevron="down"
                  :aria-label="$t('views.AdminAuditView.expand_event', { id: event.id })"
                  :data-testid="'admin-audit-event-expand-' + event.id"
                  class="inline-flex items-center rounded p-1 hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  stop-propagation
                  @update:open="toggleExpand(event.id)"
                />
              </td>
            </tr>
            <!-- The detail row is rendered as the expanded row's immediate
                 sibling. As a lone `v-if` after the loop it always appeared at
                 the BOTTOM of the table, so expanding a row near the top
                 flipped the chevron with no visible change on screen. -->
            <tr v-if="expandedId === event.id" :id="'admin-audit-event-detail-' + event.id">
              <td colspan="6" class="table-cell bg-muted">
                <div class="space-y-3">
                  <div v-if="expandedEvent?.payload_json && Object.keys(expandedEvent.payload_json).length > 0">
                    <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.details') }}</h4>
                    <JsonViewer :data="expandedEvent?.payload_json ?? null" :show-toolbar="true" :max-height="'20rem'" />
                  </div>
                  <div v-if="expandedEvent?.previous_hash" class="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <div>
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.previous_hash') }}</h4>
                      <code class="block truncate rounded bg-background px-2 py-1 text-xs font-mono" v-tooltip.top="expandedEvent.previous_hash">{{ shortId(expandedEvent.previous_hash) }}</code>
                    </div>
                    <div>
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.event_id') }}</h4>
                      <code class="block truncate rounded bg-background px-2 py-1 text-xs font-mono" v-tooltip.top="expandedEvent.id">{{ shortId(expandedEvent.id) }}</code>
                    </div>
                  </div>
                  <div v-if="expandedEvent?.request_id">
                    <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.request_id') }}</h4>
                    <code class="rounded bg-background px-2 py-1 text-xs font-mono">{{ shortId(expandedEvent.request_id) }}</code>
                  </div>
                </div>
              </td>
            </tr>
            </template>
          </tbody>
        </table>
      </div>

      <div class="flex items-center justify-between">
        <Button
          variant="secondary"
          :disabled="!canGoPrevious"
          data-testid="admin-audit-previous"
          @click="goToPreviousPage"
        >
          {{ $t('views.AdminAuditView.previous') }}
        </Button>
        <span class="text-sm text-muted-foreground">
          {{ $t('views.AdminAuditView.page_of_total', { page, count: events.length, total: total }) }}
        </span>
        <Button
          variant="secondary"
          :disabled="!nextCursor"
          data-testid="admin-audit-next"
          @click="goToNextPage"
        >
          {{ $t('views.AdminAuditView.next') }}
        </Button>
      </div>
    </template>
    </div>

    <section
      v-else
      id="admin-audit-source-system"
      role="tabpanel"
      aria-labelledby="admin-audit-tab-system"
      class="space-y-4"
      data-testid="admin-audit-system-section"
    >
      <CardHeader
        heading-level="h2"
        :title="$t('views.AdminAuditView.tab_system_events')"
        :description="$t('views.AdminAuditView.system_subtitle')"
      />

      <BaseCard padding="md">
        <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Field
            id="admin-audit-system-event-type"
            :label="$t('views.AdminAuditView.event_type')"
            label-class="mb-1 block text-xs font-medium text-muted-foreground"
          >
            <Input
              v-model="systemFilterEventType"
              type="text"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="admin-audit-system-event-type"
            />
          </Field>
          <Field
            id="admin-audit-system-org-id"
            :label="$t('views.AdminAuditView.system_organisation')"
            label-class="mb-1 block text-xs font-medium text-muted-foreground"
          >
            <Input
              v-model="systemFilterOrgId"
              type="text"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="admin-audit-system-org-id"
            />
          </Field>
          <Field
            id="admin-audit-system-date-from"
            :label="$t('views.AdminAuditView.from')"
            label-class="mb-1 block text-xs font-medium text-muted-foreground"
          >
            <Input
              v-model="systemFilterDateFrom"
              type="date"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="admin-audit-system-date-from"
            />
          </Field>
          <Field
            id="admin-audit-system-date-to"
            :label="$t('views.AdminAuditView.to')"
            label-class="mb-1 block text-xs font-medium text-muted-foreground"
          >
            <Input
              v-model="systemFilterDateTo"
              type="date"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring"
              data-testid="admin-audit-system-date-to"
            />
          </Field>
        </div>
        <div class="mt-3 flex items-center gap-2">
          <Button
            variant="secondary"
            data-testid="admin-audit-system-reset"
            @click="resetSystemFilters"
          >
            {{ $t('views.AdminAuditView.reset') }}
          </Button>
          <output
            aria-live="polite"
            class="ml-auto text-sm text-muted-foreground"
            data-testid="admin-audit-system-status"
          >
            <template v-if="systemLoading">{{ $t('views.AdminAuditView.system_loading') }}</template>
            <template v-else-if="systemError">{{ $t('views.AdminAuditView.system_failed_to_load') }} {{ systemError }}</template>
            <template v-else>{{ $t('views.AdminAuditView.system_records_count', { count: systemTotal }, systemTotal) }}</template>
          </output>
        </div>
      </BaseCard>

      <TableSkeleton
        v-if="systemLoading"
        :columns="6"
        :rows="5"
        :aria-label="$t('common.loading')"
      />

      <ErrorAlert v-else-if="systemError" :message="systemError" :on-retry="loadSystemEvents" />

      <EmptyState
        v-else-if="systemEvents.length === 0"
        :title="$t('views.AdminAuditView.system_none_found')"
        :description="$t('views.AdminAuditView.system_try_adjusting')"
      />

      <template v-else>
        <div class="table-wrapper">
          <table class="w-full">
            <thead>
              <tr>
                <th class="table-header">{{ $t('views.AdminAuditView.timestamp') }}</th>
                <th class="table-header">{{ $t('views.AdminAuditView.event_type') }}</th>
                <th class="table-header">{{ $t('views.AdminAuditView.system_organisation') }}</th>
                <th class="table-header">{{ $t('views.AdminAuditView.actor') }}</th>
                <th class="table-header">{{ $t('views.AdminAuditView.summary') }}</th>
                <th class="w-8 table-header" />
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <template v-for="event in systemEvents" :key="event.id">
              <tr
                class="cursor-pointer transition-colors hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                :data-testid="'admin-audit-system-event-row-' + event.id"
                tabindex="0"
                @click="toggleSystemExpand(event.id)"
                @keydown.enter="toggleSystemExpand(event.id)"
                @keydown.space.prevent="toggleSystemExpand(event.id)"
              >
                <td class="table-cell whitespace-nowrap">
                  {{ formatTimestamp(event.created_at) }}
                </td>
                <td class="table-cell">
                  <span :class="badgeClass(event.event_type)">
                    {{ event.event_type }}
                  </span>
                </td>
                <td class="table-cell font-mono text-xs">
                  <span v-if="event.org_id">{{ shortId(event.org_id) }}</span>
                  <span v-else class="text-muted-foreground">&mdash;</span>
                </td>
                <td class="table-cell font-mono">
                  <span v-if="event.actor_user_id">usr_{{ shortId(event.actor_user_id).replace('#', '') }}</span>
                  <span v-else class="text-muted-foreground">&mdash;</span>
                </td>
                <td class="table-cell max-w-xs truncate text-muted-foreground" v-tooltip.top="{ value: summarize(event), showDelay: 300 }">{{ summarize(event) }}</td>
                <td class="table-cell text-xs text-muted-foreground">
                  <Disclosure
                    :open="expandedSystemId === event.id"
                    :controls="'admin-audit-system-event-detail-' + event.id"
                    chevron="down"
                    :aria-label="$t('views.AdminAuditView.expand_event', { id: event.id })"
                    :data-testid="'admin-audit-system-event-expand-' + event.id"
                    class="inline-flex items-center rounded p-1 hover:bg-muted/30 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    stop-propagation
                    @update:open="toggleSystemExpand(event.id)"
                  />
                </td>
              </tr>
              <tr v-if="expandedSystemId === event.id" :id="'admin-audit-system-event-detail-' + event.id">
                <td colspan="6" class="table-cell bg-muted">
                  <div class="space-y-3">
                    <div v-if="expandedSystemEvent?.payload_json && Object.keys(expandedSystemEvent.payload_json).length > 0">
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.details') }}</h4>
                      <JsonViewer :data="expandedSystemEvent?.payload_json ?? null" :show-toolbar="true" :max-height="'20rem'" />
                    </div>
                    <div v-if="expandedSystemEvent?.org_id">
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.system_organisation') }}</h4>
                      <code class="block break-all rounded bg-background px-2 py-1 text-xs font-mono">{{ expandedSystemEvent.org_id }}</code>
                    </div>
                    <div v-if="expandedSystemEvent?.actor_user_id">
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.actor') }}</h4>
                      <code class="block break-all rounded bg-background px-2 py-1 text-xs font-mono">{{ expandedSystemEvent.actor_user_id }}</code>
                    </div>
                    <div v-if="expandedSystemEvent?.request_id">
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.request_id') }}</h4>
                      <code class="block break-all rounded bg-background px-2 py-1 text-xs font-mono">{{ expandedSystemEvent.request_id }}</code>
                    </div>
                    <div>
                      <h4 class="mb-1 text-xs font-semibold uppercase text-muted-foreground">{{ $t('views.AdminAuditView.event_id') }}</h4>
                      <code class="block break-all rounded bg-background px-2 py-1 text-xs font-mono">{{ expandedSystemEvent?.id }}</code>
                    </div>
                  </div>
                </td>
              </tr>
              </template>
            </tbody>
          </table>
        </div>

        <div class="flex items-center justify-between">
          <Button
            variant="secondary"
            :disabled="systemPage <= 1"
            data-testid="admin-audit-system-previous"
            @click="goSystemPage(systemPage - 1)"
          >
            {{ $t('views.AdminAuditView.previous') }}
          </Button>
          <span class="text-sm text-muted-foreground">
            {{ $t('views.AdminAuditView.system_page_of_total', { page: systemPage, count: systemEvents.length, total: systemTotal }) }}
          </span>
          <Button
            variant="secondary"
            :disabled="systemPage * SYSTEM_PAGE_SIZE >= systemTotal"
            data-testid="admin-audit-system-next"
            @click="goSystemPage(systemPage + 1)"
          >
            {{ $t('views.AdminAuditView.next') }}
          </Button>
        </div>
      </template>
    </section>
  </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import PageHeader from '../components/shared/PageHeader.vue'
import Disclosure from '../components/ui/Disclosure.vue'
import StateTabs, { type StateTab } from '../components/shared/StateTabs.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Button from '../components/ui/Button.vue'
import JsonViewer from '../components/shared/JsonViewer.vue'
import FilterBar from '../components/shared/FilterBar.vue'
import Notice from '../components/shared/Notice.vue'
import CardHeader from '../components/ui/CardHeader.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import SearchInput from '../components/ui/SearchInput.vue'
import { ref, computed, watch, onBeforeUnmount, onMounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { useDataFetch } from '../composables/useDataFetch'
import { useCursorPageStack } from '../composables/useCursorPageStack'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import { formatError } from '../lib/utils'
import { usePlanStore } from '../stores/planStore'
import FeatureGate from '../components/FeatureGate.vue'
import { formatApiError } from '../lib/api/formatError'
import { formatDateFilename } from '../lib/formatDate'
import { shortId } from '../utils/format'
import Select from '../components/shared/AppSelect.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import { useCurrentUser } from '../composables/useCurrentUser'
import type { paths } from '../lib/api/schema'

type AuditListQuery = paths['/api/v1/admin/audit']['get']['parameters']['query']
type SystemAuditQuery = paths['/api/v1/admin/system-audit']['get']['parameters']['query']
type AuditExportQuery = paths['/api/v1/admin/audit/export']['get']['parameters']['query']

const { t } = useI18n()

const planStore = usePlanStore()

// The system/organisation-lifecycle ledger is system-admin only: the tab that
// reveals it is rendered off the JWT is_system_admin claim, so a non-system
// admin never issues a request the backend would 403.
const { isSystemAdmin } = useCurrentUser()

interface AuditEvent {
  id: string
  event_type: string
  actor_user_id: string | null
  created_at: string | null
  resource_type: string | null
  resource_id: string | null
  payload_json: Record<string, unknown> | null
  request_id: string | null
  previous_hash: string | null
}
interface AuditPage {
  items: AuditEvent[]
  total: number
  next_cursor: string | null
}

interface SystemAuditEvent {
  id: string
  event_type: string
  org_id: string | null
  actor_user_id: string | null
  resource_type: string | null
  resource_id: string | null
  payload_json: Record<string, unknown> | null
  request_id: string | null
  created_at: string | null
}
interface SystemAuditPage {
  items: SystemAuditEvent[]
  total: number
  page: number
  page_size: number
}

// Mirrors the dict returned by `verify_chain` /
// `backend/src/modulo/core/audit_logger/__init__.py::_make_verify_result`.
// The endpoint publishes an untyped `{[key: string]: unknown}` response, so
// this interface is the only place the real wire contract is written down.
interface ChainContinuityGap {
  started_at: string | null
  ended_at: string | null
  reason: string
}

interface ChainContinuity {
  status: string
  reason: string | null
  last_verified_at: string | null
  last_event_at: string | null
  continuous_since: string | null
  gap: ChainContinuityGap | null
  expected_activity?: {
    active_runs: number
    gap_threshold_minutes: number
  }
}

interface ChainVerification {
  valid: boolean
  total_events: number
  checked_events: number
  truncated: boolean
  first_gap_index: number | null
  first_tampered_id: string | null
  chain_head_match: boolean | null
  chain_count_mismatch: boolean | null
  detail: string | null
  inconclusive?: boolean
  continuity?: ChainContinuity | null
}

const chainHealth = ref<ChainContinuity | null>(null)
const chainHealthLoading = ref(false)
const chainHealthError = ref<string | null>(null)

function chainGapLabel(continuity: ChainContinuity): string {
  if (continuity.gap) return continuity.gap.reason
  if (continuity.status === 'verified') return t('views.AdminAuditView.chain_health_no_gap')
  if (continuity.reason) return continuity.reason
  return t('views.AdminAuditView.chain_health_not_available')
}

const CHAIN_STATUS_KEYS: Record<string, string> = {
  verified: 'views.AdminAuditView.chain_health_status_verified',
  lapse_detected: 'views.AdminAuditView.chain_health_status_lapse_detected',
  broken_chain: 'views.AdminAuditView.chain_health_status_broken_chain',
  unverified: 'views.AdminAuditView.chain_health_status_unverified',
}

function statusLabelKey(status: string): string {
  return CHAIN_STATUS_KEYS[status] ?? 'views.AdminAuditView.chain_health_status_unknown'
}

function isChainContinuity(value: unknown): value is ChainContinuity {
  return typeof value === 'object' && value !== null && typeof (value as { status?: unknown }).status === 'string'
}

function chainHealthErrorMessage(detail: string): string {
  return `${t('views.AdminAuditView.chain_health_error')} ${detail}`
}

async function loadChainHealth() {
  chainHealthLoading.value = true
  chainHealthError.value = null
  chainHealth.value = null
  try {
    const res = await api.GET('/api/v1/admin/audit/verify')
    if (res.error) {
      chainHealthError.value = chainHealthErrorMessage(formatError(res.error))
      return
    }
    const data = res.data as unknown as ChainVerification | undefined
    if (isChainContinuity(data?.continuity)) {
      chainHealth.value = data.continuity
    } else {
      chainHealthError.value = chainHealthErrorMessage(t('views.AdminAuditView.chain_health_not_available'))
    }
  } catch (e: unknown) {
    chainHealthError.value = chainHealthErrorMessage(formatApiError(e))
  } finally {
    chainHealthLoading.value = false
  }
}

// The summary heuristic only needs these three fields, so both audit sources
// (the org chain and the durable system ledger) share one implementation.
type Summarisable = Pick<AuditEvent, 'event_type' | 'resource_type' | 'payload_json'>

const SYSTEM_PAGE_SIZE = 50

// Two audit sources behind one view: the hash-chained per-organisation trail
// (default) and the org-independent durable ledger that survives a hard org
// delete. `auditSource` is the single switch between the two panels.
const auditSource = ref<'org' | 'system'>('org')

const auditSourceTabs = computed<StateTab[]>(() => [
  { id: 'org', label: t('views.AdminAuditView.tab_org_events') },
  { id: 'system', label: t('views.AdminAuditView.tab_system_events') },
])

/** Only the two declared sources are selectable, whatever a caller sends. */
function onAuditSourceSelected(id: string) {
  const next = auditSourceTabs.value.find((tab) => tab.id === id)?.id
  if (next === 'org' || next === 'system') auditSource.value = next
}

const systemPage = ref(1)
const systemFilterEventType = ref('')
const systemFilterOrgId = ref('')
const systemFilterDateFrom = ref('')
const systemFilterDateTo = ref('')
const systemEvents = ref<SystemAuditEvent[]>([])
const systemTotal = ref(0)
const systemLoading = ref(false)
const systemError = ref<string | null>(null)
const expandedSystemId = ref<string | null>(null)
const expandedSystemEvent = ref<SystemAuditEvent | null>(null)

const {
  cursor,
  nextCursor,
  page,
  canGoPrevious,
  goToNextPage,
  goToPreviousPage,
  reset: resetPager,
} = useCursorPageStack(() => loadEvents())

// Filter refs must be declared BEFORE the useDataFetch call: the fetcher
// invokes buildQuery(), which reads them. Declaring them after caused a TDZ
// ReferenceError on the initial fetch (FAR-608).
const filterEventType = ref('')
const filterActor = ref('')
const filterDateFrom = ref('')
const filterDateTo = ref('')
const filterTargetType = ref('__all__')

const { data: auditData, loading, error, load: loadEvents } = useDataFetch(
  async () => {
    const res = await api.GET('/api/v1/admin/audit', { params: { query: buildQuery() } })
    nextCursor.value = (res.data as unknown as AuditPage | null)?.next_cursor ?? null
    return res
  },
  { initialValue: { items: [] as AuditEvent[], total: 0, next_cursor: null as string | null } }
)

const auditPage = computed(() => auditData.value as unknown as AuditPage)
const events = computed(() => auditPage.value.items ?? [])
const total = computed(() => auditPage.value.total ?? 0)

const expandedId = ref<string | null>(null)
const expandedEvent = ref<AuditEvent | null>(null)

const exporting = ref(false)
const exportingJsonl = ref(false)
// STATE-2: an export failure is its own condition. It must not overwrite the
// list's error channel, because that replaced the whole table with an
// ErrorAlert whose Retry re-fetched the list instead of retrying the export.
interface ExportFailure {
  message: string
  retry: () => void
}
const exportFailure = ref<ExportFailure | null>(null)
const verifying = ref(false)
const chainResult = ref<{ valid: boolean; inconclusive?: boolean; checked_events?: number; error?: string } | null>(null)

function formatActor(event: AuditEvent): string {
  // Prefer the semantic actor label the backend composed at emit time
  // (trigger identity / "system"); fall back to the user id rendering.
  const label = (event.payload_json as Record<string, unknown> | null | undefined)?.actor
  if (typeof label === 'string' && label.length > 0) return label
  if (!event.actor_user_id) return '—'
  return 'usr_' + shortId(event.actor_user_id).replace('#', '')
}

function formatTimestamp(ts: string | null): string {
  if (!ts) return '—'
  const d = new Date(ts)
  return d.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function badgeClass(eventType: string): string {
  if (eventType.startsWith('pipeline.')) return 'badge badge-context-blue'
  if (eventType.startsWith('run.completed')) return 'badge badge-status-success'
  if (eventType.startsWith('run.failed')) return 'badge badge-status-destructive'
  if (eventType.startsWith('run.')) return 'badge badge-status-warning'
  if (eventType.startsWith('user.')) return 'badge badge-context-purple'
  if (eventType.startsWith('team.')) return 'badge badge-context-indigo'
  if (eventType.startsWith('schema.')) return 'badge badge-context-cyan'
  if (eventType.startsWith('connector.')) return 'badge badge-context-orange'
  if (eventType.startsWith('model_backend.')) return 'badge badge-context-pink'
  if (eventType.startsWith('sso_provider.')) return 'badge badge-context-slate'
  if (eventType.startsWith('settings.')) return 'badge badge-context-slate'
  if (eventType.startsWith('api_key.')) return 'badge badge-context-rose'
  if (eventType.startsWith('export.')) return 'badge badge-context-blue'
  return 'badge badge-context-slate'
}

function summarize(event: Summarisable): string {
  // Prefer the descriptive summary the backend composed at emit time (part of
  // the hash-chained payload); the heuristic below is the legacy fallback for
  // events written before summaries existed.
  const provided = event.payload_json?.summary
  if (typeof provided === 'string' && provided.length > 0) return provided

  const et = event.event_type
  const action = et.includes('.') ? et.split('.').at(1)! : et
  const resource = event.resource_type ?? 'resource'

  const p = event.payload_json ?? {}
  const name = (p as Record<string, unknown>).name ?? (p as Record<string, unknown>).display_name ?? null

  // I18N-1: this fallback is user-facing copy, so it goes through the message
  // catalogue like every other string in the view rather than being
  // concatenated in English here.
  const capitalisedAction = action.charAt(0).toUpperCase() + action.slice(1)
  const nameText = typeof name === 'string' ? name : JSON.stringify(name)
  return name
    ? t('views.AdminAuditView.summary_fallback_named', {
        action: capitalisedAction,
        resource,
        name: nameText,
      })
    : t('views.AdminAuditView.summary_fallback', {
        action: capitalisedAction,
        resource,
      })
}

function toggleExpand(id: string) {
  if (expandedId.value === id) {
    expandedId.value = null
    expandedEvent.value = null
    return
  }
  expandedId.value = id
  expandedEvent.value = events.value.find(e => e.id === id) ?? null
}

function buildQuery(): AuditListQuery {
  const q: AuditListQuery = { limit: 50 }
  if (cursor.value) q.cursor = cursor.value
  if (filterEventType.value) q.event_type = filterEventType.value
  if (filterActor.value) q.user_id = filterActor.value
  if (filterDateFrom.value) q.from_date = filterDateFrom.value
  if (filterDateTo.value) q.to_date = filterDateTo.value
  if (filterTargetType.value !== '__all__') q.entity_type = filterTargetType.value
  return q
}

function applyAutoFilters() {
  resetPager()
  void loadEvents()
}

// Auto-apply on dropdown/select filter changes (immediate)
watch(filterEventType, applyAutoFilters)
watch(filterTargetType, applyAutoFilters)

// Auto-apply on text/date filter changes (debounced)
let actorDebounce: ReturnType<typeof setTimeout> | null = null
watch(filterActor, () => {
  if (actorDebounce) clearTimeout(actorDebounce)
  actorDebounce = setTimeout(applyAutoFilters, 300)
})

let dateFromDebounce: ReturnType<typeof setTimeout> | null = null
watch(filterDateFrom, () => {
  if (dateFromDebounce) clearTimeout(dateFromDebounce)
  dateFromDebounce = setTimeout(applyAutoFilters, 300)
})

let dateToDebounce: ReturnType<typeof setTimeout> | null = null
watch(filterDateTo, () => {
  if (dateToDebounce) clearTimeout(dateToDebounce)
  dateToDebounce = setTimeout(applyAutoFilters, 300)
})

function resetFilters() {
  filterEventType.value = ''
  filterActor.value = ''
  filterDateFrom.value = ''
  filterDateTo.value = ''
  filterTargetType.value = '__all__'
  resetPager()
  void loadEvents()
}

function buildSystemQuery(): SystemAuditQuery {
  const q: SystemAuditQuery = { page: systemPage.value, page_size: SYSTEM_PAGE_SIZE }
  if (systemFilterEventType.value) q.event_type = systemFilterEventType.value
  if (systemFilterOrgId.value) q.org_id = systemFilterOrgId.value
  if (systemFilterDateFrom.value) q.from_date = systemFilterDateFrom.value
  if (systemFilterDateTo.value) q.to_date = systemFilterDateTo.value
  return q
}

async function loadSystemEvents() {
  systemLoading.value = true
  systemError.value = null
  try {
    const { data, error: err } = await api.GET('/api/v1/admin/system-audit', {
      params: { query: buildSystemQuery() },
    })
    if (err) {
      systemError.value = formatError(err)
      return
    }
    const page = data as unknown as SystemAuditPage | undefined
    systemEvents.value = page?.items ?? []
    systemTotal.value = page?.total ?? 0
  } catch (e: unknown) {
    systemError.value = formatApiError(e)
  } finally {
    systemLoading.value = false
  }
}

function applySystemFilters() {
  systemPage.value = 1
  void loadSystemEvents()
}

function resetSystemFilters() {
  systemFilterEventType.value = ''
  systemFilterOrgId.value = ''
  systemFilterDateFrom.value = ''
  systemFilterDateTo.value = ''
  systemPage.value = 1
  void loadSystemEvents()
}

function goSystemPage(page: number) {
  if (page < 1) return
  systemPage.value = page
  void loadSystemEvents()
}

function toggleSystemExpand(id: string) {
  if (expandedSystemId.value === id) {
    expandedSystemId.value = null
    expandedSystemEvent.value = null
    return
  }
  expandedSystemId.value = id
  expandedSystemEvent.value = systemEvents.value.find(e => e.id === id) ?? null
}

// Switching to the ledger fetches it (the first switch is the initial load);
// filters apply immediately on the dropdown/date controls and debounced on the
// free-text fields, mirroring the organisation trail above.
watch(auditSource, (source) => {
  if (source === 'system') void loadSystemEvents()
})

let systemDebounce: ReturnType<typeof setTimeout> | null = null
const applySystemFiltersDebounced = () => {
  if (systemDebounce) clearTimeout(systemDebounce)
  systemDebounce = setTimeout(applySystemFilters, 300)
}
watch([systemFilterEventType, systemFilterOrgId], applySystemFiltersDebounced)
watch([systemFilterDateFrom, systemFilterDateTo], applySystemFiltersDebounced)

// Pending debounced filter refetches must not outlive the component. A timer
// that fires after unmount would call the API and update state on a dead
// component; in tests it also pollutes a later spec's shared API mock with a
// stale page-1 request (observed as a flaky AdminAuditView pagination spec).
onBeforeUnmount(() => {
  if (actorDebounce) clearTimeout(actorDebounce)
  if (dateFromDebounce) clearTimeout(dateFromDebounce)
  if (dateToDebounce) clearTimeout(dateToDebounce)
  if (systemDebounce) clearTimeout(systemDebounce)
})

/** Record a failed export so its Retry re-runs the export, not the list load. */
function setExportError(message: string, format: 'csv' | 'jsonl') {
  exportFailure.value = {
    message,
    retry: () => {
      exportFailure.value = null
      if (format === 'csv') void exportCsv()
      else void exportJsonl()
    },
  }
}

/** Page through the export endpoint once, shared by the CSV and JSONL exporters. */
async function fetchAllExportEvents(format: 'csv' | 'jsonl'): Promise<AuditEvent[] | null> {
  const allEvents: AuditEvent[] = []
  let page = 1
  const pageSize = 1000
  let totalPages = 1

  while (page <= totalPages) {
    const { data, error: err } = await api.GET('/api/v1/admin/audit/export', {
      params: {
        query: {
          page,
          page_size: pageSize,
          event_type: filterEventType.value || undefined,
          user_id: filterActor.value || undefined,
          entity_type: filterTargetType.value !== '__all__' ? filterTargetType.value : undefined,
          from_date: filterDateFrom.value || undefined,
          to_date: filterDateTo.value || undefined,
        } satisfies AuditExportQuery,
      },
    })
    if (err) {
      setExportError(`${t('views.AdminAuditView.export_failed')} ${formatError(err)}`, format)
      return null
    }
    if (!data) break
    const exportPage = data as unknown as AuditPage
    allEvents.push(...exportPage.items)
    totalPages = Math.ceil(exportPage.total / pageSize)
    page++
  }

  return allEvents
}

async function exportCsv() {
  exporting.value = true
  exportFailure.value = null
  try {
    const allEvents = await fetchAllExportEvents('csv')
    if (!allEvents) return

    const headers = [
      t('views.AdminAuditView.timestamp'),
      t('views.AdminAuditView.event_type'),
      t('views.AdminAuditView.actor_id'),
      t('views.AdminAuditView.target_type'),
      t('views.AdminAuditView.target_id'),
      t('views.AdminAuditView.summary'),
      t('views.AdminAuditView.request_id'),
      t('views.AdminAuditView.previous_hash'),
    ]
    const rows = allEvents.map(e => [
      e.created_at ?? '',
      e.event_type,
      e.actor_user_id ?? '',
      e.resource_type ?? '',
      e.resource_id ?? '',
      summarize(e).replaceAll('"', '""'),
      e.request_id ?? '',
      e.previous_hash ?? '',
    ])
    const csvContent = [
      headers.join(','),
      ...rows.map(r => r.map(v => `"${v}"`).join(',')),
    ].join('\n')

    const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `audit-log-${formatDateFilename(new Date())}.csv`
    a.click()
    URL.revokeObjectURL(url)
  } catch (e: unknown) {
    setExportError(`${t('views.AdminAuditView.export_failed')} ${formatApiError(e)}`, 'csv')
  } finally {
    exporting.value = false
  }
}

async function verifyChain() {
  verifying.value = true
  chainResult.value = null
  try {
    const res = await api.GET('/api/v1/admin/audit/verify')
    const data = res.data as unknown as ChainVerification | undefined
    const err = res.error
    if (err) {
      chainResult.value = { valid: false, error: formatError(err) }
      chainHealth.value = null
      chainHealthError.value = chainHealthErrorMessage(formatError(err))
    } else if (data) {
      chainResult.value = {
        valid: data.valid !== false,
        inconclusive: data.inconclusive === true,
        checked_events: data.checked_events,
        error: data.detail || undefined,
      }
      if (isChainContinuity(data.continuity)) {
        chainHealth.value = data.continuity
        chainHealthError.value = null
      }
    }
  } catch (e: unknown) {
    chainResult.value = { valid: false, error: formatApiError(e) }
    chainHealth.value = null
    chainHealthError.value = chainHealthErrorMessage(formatApiError(e))
  } finally {
    verifying.value = false
  }
}

async function exportJsonl() {
  exportingJsonl.value = true
  exportFailure.value = null
  try {
    const allEvents = await fetchAllExportEvents('jsonl')
    if (!allEvents) return

    const jsonl = allEvents.map(e => JSON.stringify(e)).join('\n')
    const blob = new Blob([jsonl], { type: 'application/x-ndjson' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `audit-log-${formatDateFilename(new Date())}.jsonl`
    a.click()
    URL.revokeObjectURL(url)
  } catch (e: unknown) {
    setExportError(`${t('views.AdminAuditView.export_failed')} ${formatApiError(e)}`, 'jsonl')
  } finally {
    exportingJsonl.value = false
  }
}

onMounted(() => {
  void loadChainHealth()
})

planStore.fetchPlan()
</script>
