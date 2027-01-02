<template>
  <FeatureGate feature-name="error_tracking" show-disabled>
  <div class="page-wide">
    <BackLink :to="backLinkTarget" :label="$t('views.AdminErrorDetailView.back_to_error_dashboard')" />
    <PageHeader
      :title="$t('views.AdminErrorDetailView.error_group_detail')"
      :subtitle="$t('views.AdminErrorDetailView.subtitle')"
    >
      <template #right>
        <Button
          variant="secondary"
          data-testid="admin-error-detail-back"
          @click="goBack"
        >
          <ArrowLeft class="mr-1 inline-block h-4 w-4" aria-hidden="true" />
          {{ $t('views.AdminErrorDetailView.back') }}
        </Button>
        <!-- FAR-2304: the canonical support reference (group id, fingerprint,
             level, count, source) in one copy action. Available in instance scope
             too — copying is read-only. -->
        <Button
          v-if="group"
          variant="secondary"
          data-testid="admin-error-detail-copy-support"
          @click="copySupportReference"
        >
          {{ supportCopied ? $t('views.AdminErrorDetailView.support_reference_copied') : $t('views.AdminErrorDetailView.copy_support_reference') }}
        </Button>
      </template>
    </PageHeader>

    <div v-if="loading" data-testid="admin-error-detail-loading">
      <!-- Live region carries only the status text; the skeleton blocks are
           layout, not phrasing content, so they are siblings. -->
      <output class="sr-only" aria-live="polite">{{ $t('common.loading') }}</output>
      <div class="space-y-4" aria-busy="true">
        <div class="grid grid-cols-1 gap-4 lg:grid-cols-3">
          <CardSkeleton v-for="n in 3" :key="'summary-' + n" :heading="false" :lines="2" />
        </div>
        <CardSkeleton :lines="1" />
        <CardSkeleton :lines="2" />
      </div>
    </div>
    <EmptyState
      v-else-if="unattributedUnavailable"
      :title="$t('views.AdminErrorDetailView.unattributed_unconfigured_title')"
      :description="$t('views.AdminErrorDetailView.unattributed_unconfigured_description')"
      data-testid="admin-error-detail-unattributed-unconfigured"
    />
    <ErrorAlert v-else-if="error" :message="error" :on-retry="loadDetail" />
    <template v-else-if="group">
      <BaseCard
        v-if="isInstanceScope"
        variant="muted"
        padding="sm"
        class="border border-border text-sm text-muted-foreground"
        aria-live="polite"
        data-testid="admin-error-detail-instance-readonly"
      >
        {{ $t('views.AdminErrorDetailView.instance_scope_readonly') }}
      </BaseCard>
      <div class="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <StatCard :label="$t('views.AdminErrorDetailView.level')" color="muted">
          <template #content>
            <p class="mt-0.5">
              <Badge :variant="levelBadgeVariant(group.level_peak)">{{ group.level_peak }}</Badge>
            </p>
          </template>
        </StatCard>
        <StatCard :label="$t('views.AdminErrorDetailView.status')" color="muted">
          <template #content>
            <p class="mt-0.5">
              <Badge
                v-if="statusBadgeVariant(group.status)"
                :variant="statusBadgeVariant(group.status)"
                class="capitalize"
              >{{ group.status }}</Badge>
              <span v-else class="badge capitalize">{{ group.status }}</span>
            </p>
          </template>
        </StatCard>
        <StatCard :label="$t('views.AdminErrorDetailView.occurrences')" :value="group.count" />
      </div>

      <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <DataCard>
          <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.first_seen') }}</span>
          <p class="mt-0.5 text-sm">{{ formatErrorDate(group.first_seen) }}</p>
        </DataCard>
        <DataCard>
          <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.last_seen') }}</span>
          <p class="mt-0.5 text-sm">{{ formatErrorDate(group.last_seen) }}</p>
        </DataCard>
      </div>

      <!-- FAR-2374: every error-record write is gated on `errors.manage`
           (admin) by FAR-2373. A viewer keeps the whole READ surface but no
           write control is actionable, and each disabled control is described
           with the reason — via aria-describedby for assistive tech plus the
           shared v-tooltip affordance. The tooltip sits on the wrapping span
           because a disabled control swallows hover events, so a tooltip bound
           directly to it would never open. -->
      <DataCard
        v-if="!isInstanceScope"
        heading-level="h2"
        :title="$t('views.AdminErrorDetailView.actions')"
      >
        <p
          v-if="!canManageErrors"
          id="admin-error-status-admin-help"
          class="mb-3 text-xs text-muted-foreground"
          data-testid="admin-error-detail-status-admin-help"
        >
          {{ statusAdminHelp }}
        </p>
        <div class="flex flex-wrap items-center gap-3">
          <span v-tooltip.top="{ value: statusAdminHelp, disabled: canManageErrors }" class="inline-flex">
            <Button
              variant="secondary"
              :disabled="!canManageErrors || group.status === 'acknowledged'"
              :aria-describedby="statusAdminDescribedBy"
              data-testid="admin-error-detail-acknowledge"
              @click="updateStatus('acknowledged')"
            >
              {{ $t('views.AdminErrorDetailView.acknowledge') }}
            </Button>
          </span>
          <span v-tooltip.top="{ value: statusAdminHelp, disabled: canManageErrors }" class="inline-flex">
            <Button
              variant="secondary"
              :disabled="!canManageErrors || group.status === 'resolved'"
              :aria-describedby="statusAdminDescribedBy"
              data-testid="admin-error-detail-resolve"
              @click="updateStatus('resolved')"
            >
              {{ $t('views.AdminErrorDetailView.resolve') }}
            </Button>
          </span>
          <span v-tooltip.top="{ value: statusAdminHelp, disabled: canManageErrors }" class="inline-flex">
            <Button
              variant="secondary"
              :disabled="!canManageErrors || group.status === 'archived'"
              :aria-describedby="statusAdminDescribedBy"
              data-testid="admin-error-detail-archive"
              @click="updateStatus('archived')"
            >
              {{ $t('views.AdminErrorDetailView.archive') }}
            </Button>
          </span>
          <div class="ml-auto flex flex-col items-end gap-1">
            <div class="flex items-center gap-2">
              <label for="assignee-select" class="text-xs text-muted-foreground">{{ $t('views.AdminErrorDetailView.assign_to') }}</label>
              <span
                v-tooltip.top="{ value: assignAdminHelp, disabled: canManageErrors }"
                class="inline-flex"
                :class="{ 'opacity-60': !canManageErrors }"
              >
                <Select
                  v-model="assigneeId"
                  :aria-label="$t('views.AdminErrorDetailView.assign_to')"
                  :disabled="!canManageErrors"
                  :pt="assignSelectPt"
                  @update:model-value="updateAssignee"
                  :placeholder="$t('views.AdminErrorDetailView.unassigned')"
                  id="assignee-select"
                  data-testid="admin-error-detail-assignee"
                  :options="users.map(user => ({ value: user.id, label: user.display_name || user.email }))"
                  option-label="label"
                  option-value="value"
                >
                  <template #option="{ option }">
                    <span :data-value="option.value">{{ option.label }}</span>
                  </template>
                </Select>
              </span>
            </div>
            <p
              v-if="!canManageErrors"
              id="admin-error-assign-admin-help"
              class="text-xs text-muted-foreground"
              data-testid="admin-error-detail-assign-admin-help"
            >
              {{ assignAdminHelp }}
            </p>
          </div>
        </div>
      </DataCard>

      <DataCard
        v-if="sampleEvent"
        heading-level="h2"
        :title="$t('views.AdminErrorDetailView.message')"
      >
        <p class="mb-2 text-xs text-muted-foreground">
          {{ $t('views.AdminErrorDetailView.fingerprint') }}: <span class="font-mono">{{ shortId(group.fingerprint) }}</span>
        </p>
        <p class="rounded-lg bg-muted p-3 text-sm font-mono">{{ sampleEvent.message }}</p>

        <div v-if="sampleEvent.stacktrace" class="mt-4">
          <Disclosure
            v-model:open="showStacktrace"
            :label="$t('views.AdminErrorDetailView.stacktrace')"
            class="flex items-center gap-1 rounded text-sm font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            data-testid="admin-error-detail-toggle-stacktrace"
          >
            <pre class="mt-2 max-h-96 overflow-auto rounded-lg bg-muted p-3 text-xs leading-relaxed"><code>{{ sampleEvent.stacktrace }}</code></pre>
          </Disclosure>
        </div>

        <div v-if="sampleEvent.context_json && Object.keys(sampleEvent.context_json).length > 0" class="mt-4">
          <Disclosure
            v-model:open="showContext"
            :label="$t('views.AdminErrorDetailView.context_json')"
            class="flex items-center gap-1 rounded text-sm font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            data-testid="admin-error-detail-toggle-context"
          >
            <JsonViewer :data="sampleEvent.context_json" :show-toolbar="true" :max-height="'16rem'" />
          </Disclosure>
        </div>

        <div class="mt-4 grid grid-cols-2 gap-4 text-sm">
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.source') }}</span>
            <p class="mt-0.5 capitalize">{{ sampleEvent.source }}</p>
          </div>
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.environment') }}</span>
            <p class="mt-0.5 capitalize">{{ sampleEvent.environment || '—' }}</p>
          </div>
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.version') }}</span>
            <p class="mt-0.5">{{ sampleEvent.version || '—' }}</p>
          </div>
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.event_id') }}</span>
            <p class="mt-0.5 font-mono text-xs">{{ shortId(sampleEvent.id) }}</p>
          </div>
        </div>
      </DataCard>

      <DataCard
        heading-level="h2"
        :title="$t('views.AdminErrorDetailView.raw_events', { count: eventsTotal })"
      >
        <div v-if="eventsLoading" class="py-2" data-testid="admin-error-detail-events-loading">
          <!-- Live region carries only the status text; the skeleton blocks are
               layout, not phrasing content, so they are siblings. -->
          <output class="sr-only" aria-live="polite">{{ $t('common.loading') }}</output>
          <div class="space-y-2" aria-busy="true">
            <SkeletonBlock v-for="n in 3" :key="'event-skeleton-' + n" height-class="h-12 w-full" />
          </div>
        </div>
        <EmptyState
          v-else-if="events.length === 0"
          :title="$t('views.AdminErrorDetailView.no_raw_events_loaded')"
          :description="$t('views.AdminErrorDetailView.no_raw_events_description')"
        />
        <template v-else>
          <div class="divide-y">
            <div
              v-for="evt in events"
              :key="evt.id"
              class="py-3 first:pt-0 last:pb-0"
            >
              <div class="flex items-center justify-between">
                <Badge :variant="levelBadgeVariant(evt.level)">{{ evt.level }}</Badge>
                <span class="text-xs text-muted-foreground">{{ formatErrorDate(evt.created_at) }}</span>
              </div>
              <p class="mt-1 text-sm font-mono">{{ evt.message }}</p>
              <div class="mt-1 flex gap-3 text-xs text-muted-foreground">
                <span class="capitalize">{{ evt.source }}</span>
                <span v-if="evt.environment" class="capitalize">{{ evt.environment }}</span>
                <span v-if="evt.version">v{{ evt.version }}</span>
              </div>
            </div>
          </div>
          <div class="mt-3 flex items-center justify-between border-t pt-3">
            <span class="text-sm text-muted-foreground">
              {{ $t('views.AdminErrorDetailView.events_of', { count: events.length, total: eventsTotal }) }}
            </span>
            <div class="flex gap-2">
              <Button
                variant="secondary"
                size="sm"
                :disabled="eventsOffset <= 0"
                data-testid="admin-error-detail-events-prev"
                @click="loadEvents(eventsOffset - eventsLimit)"
              >
                {{ $t('views.AdminErrorDetailView.previous') }}
              </Button>
              <Button
                variant="secondary"
                size="sm"
                :disabled="eventsOffset + eventsLimit >= eventsTotal"
                data-testid="admin-error-detail-events-next"
                @click="loadEvents(eventsOffset + eventsLimit)"
              >
                {{ $t('views.AdminErrorDetailView.next') }}
              </Button>
            </div>
          </div>
        </template>
      </DataCard>
    </template>

    <template v-else-if="unattributedRecord">
      <BaseCard
        variant="muted"
        padding="sm"
        class="mb-4 border border-border text-sm text-muted-foreground"
        aria-live="polite"
        data-testid="admin-error-detail-unattributed-readonly"
      >
        {{ $t('views.AdminErrorDetailView.unattributed_readonly') }}
      </BaseCard>
      <div class="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <StatCard :label="$t('views.AdminErrorDetailView.http_status')" color="muted">
          <template #content>
            <p class="mt-0.5 font-mono">{{ unattributedRecord.status_code }}</p>
          </template>
        </StatCard>
        <StatCard :label="$t('views.AdminErrorDetailView.level')" color="muted">
          <template #content>
            <p class="mt-0.5">
              <Badge :variant="levelBadgeVariant(unattributedRecord.level)">{{ unattributedRecord.level }}</Badge>
            </p>
          </template>
        </StatCard>
        <StatCard :label="$t('views.AdminErrorDetailView.occurrences')" :value="unattributedRecord.occurrence_count" />
      </div>

      <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <DataCard>
          <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.first_seen') }}</span>
          <p class="mt-0.5 text-sm">{{ formatErrorDate(unattributedRecord.first_seen) }}</p>
        </DataCard>
        <DataCard>
          <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.last_seen') }}</span>
          <p class="mt-0.5 text-sm">{{ formatErrorDate(unattributedRecord.last_seen) }}</p>
        </DataCard>
      </div>

      <DataCard heading-level="h2" :title="$t('views.AdminErrorDetailView.sample')">
        <div class="grid grid-cols-1 gap-4 text-sm sm:grid-cols-2">
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.route') }}</span>
            <p class="mt-0.5 font-mono break-all">{{ unattributedRoute }}</p>
          </div>
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.correlation_id') }}</span>
            <p class="mt-0.5 font-mono break-all">{{ unattributedRecord.correlation_id || '—' }}</p>
          </div>
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.error_class') }}</span>
            <p class="mt-0.5 font-mono break-all">{{ unattributedRecord.error_class }}</p>
          </div>
          <div>
            <span class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminErrorDetailView.source') }}</span>
            <p class="mt-0.5 capitalize">{{ unattributedRecord.source || '—' }}</p>
          </div>
        </div>
        <p class="mt-4 rounded-lg bg-muted p-3 text-sm font-mono">{{ unattributedRecord.message }}</p>
        <div v-if="unattributedRecord.stacktrace" class="mt-4">
          <Disclosure
            v-model:open="showStacktrace"
            :label="$t('views.AdminErrorDetailView.stacktrace')"
            class="flex items-center gap-1 rounded text-sm font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            data-testid="admin-error-detail-toggle-stacktrace"
          >
            <pre class="mt-2 max-h-96 overflow-auto rounded-lg bg-muted p-3 text-xs leading-relaxed"><code>{{ unattributedRecord.stacktrace }}</code></pre>
          </Disclosure>
        </div>
        <div v-if="unattributedRecord.context_json && Object.keys(unattributedRecord.context_json).length > 0" class="mt-4">
          <Disclosure
            v-model:open="showContext"
            :label="$t('views.AdminErrorDetailView.context_json')"
            class="flex items-center gap-1 rounded text-sm font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            data-testid="admin-error-detail-toggle-context"
          >
            <JsonViewer :data="unattributedRecord.context_json" :show-toolbar="true" :max-height="'16rem'" />
          </Disclosure>
        </div>
        <p class="mt-4 text-xs text-muted-foreground" data-testid="admin-error-detail-unattributed-sample-note">
          {{ $t('views.AdminErrorDetailView.unattributed_sample_note') }}
        </p>
      </DataCard>
    </template>
  </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import PageHeader from '../components/shared/PageHeader.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import DataCard from '../components/ui/DataCard.vue'
import Button from '../components/ui/Button.vue'
import CardSkeleton from '../components/ui/CardSkeleton.vue'
import StatCard from '../components/ui/StatCard.vue'
import JsonViewer from '../components/shared/JsonViewer.vue'
import Disclosure from '../components/ui/Disclosure.vue'
import SkeletonBlock from '../components/shared/SkeletonBlock.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import { ref, computed, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { ArrowLeft } from '@lucide/vue'
import { fetchErrorGroup, updateErrorGroup, fetchErrorGroupEvents, fetchInstanceErrorGroup, fetchInstanceErrorGroupEvents, isUnconfiguredSystemDatabaseError, type ErrorGroupDetail, type ErrorEventDetail, type ErrorEventListResponse, type UnattributedErrorEvent } from '../lib/api/errors'
import { api } from '../lib/api/client'
import { useCurrentUser } from '../composables/useCurrentUser'
import { useDataFetch } from '../composables/useDataFetch'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import BackLink from '../components/BackLink.vue'
import FeatureGate from '../components/FeatureGate.vue'
import { formatApiError } from '../lib/api/formatError'
import { shortId } from '../utils/format'
import { formatErrorDate, levelBadgeVariant, statusBadgeVariant } from '../utils/errorGroupPresentation'
import Badge from '../components/ui/Badge.vue'
import Select from '../components/shared/AppSelect.vue'
import { buildErrorGroupSupportReference } from '../lib/supportReference'
import { useErrorAdminActions } from '../composables/useErrorAdminActions'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()
const errorId = route.params.id as string

// FAR-1547: ?scope=instance renders this group from the SYSTEM_ORG_ID sentinel
// partition (read-only — the instance surface has no PATCH). The scope travels
// in the query so the back link returns to the same tab it came from. Mirrors
// the list view: without the is_system_admin claim the param resolves to the
// tenant scope, and the backend independently refuses any instance read with
// 403, so a forged param can never surface sentinel rows.
// FAR-3815: ?scope=unattributed renders one retained record that belongs to no
// organisation at all (pre-auth failures), also read-only and system-admin
// only.
const { isSystemAdmin } = useCurrentUser()
const isInstanceScope = isSystemAdmin.value && route.query?.scope === 'instance'
const isUnattributedScope = isSystemAdmin.value && route.query?.scope === 'unattributed'

// FAR-2374: the same admin-only permission that gates the PATCH endpoint. The
// detail view already refuses to render the actions card in instance scope, so
// this only distinguishes an admin from a viewer WITHIN the tenant scope.
const { canManageErrors } = useErrorAdminActions()

const STATUS_ADMIN_HELP_ID = 'admin-error-status-admin-help'
const ASSIGN_ADMIN_HELP_ID = 'admin-error-assign-admin-help'

const statusAdminHelp = computed(() => t('views.AdminErrorDetailView.admin_only_status_help'))
const assignAdminHelp = computed(() => t('views.AdminErrorDetailView.admin_only_assign_help'))

// Only referenced while the matching help text is rendered, so an admin never
// carries a dangling aria-describedby reference.
const statusAdminDescribedBy = computed(() =>
  canManageErrors.value ? undefined : STATUS_ADMIN_HELP_ID,
)

// PrimeVue forwards fallthrough attrs to the Select's wrapper, not to the
// focusable combobox, so the assignee hint is routed through `pt.label` — the
// same pattern the environment-profile form uses.
const assignSelectPt = computed(() =>
  canManageErrors.value
    ? {}
    : { label: { 'aria-describedby': ASSIGN_ADMIN_HELP_ID } },
)

const showStacktrace = ref(false)
const showContext = ref(false)

const assigneeId = ref('')
const users = ref<Array<{ id: string; email: string; display_name: string }>>([])

const events = ref<ErrorEventDetail[]>([])
const eventsTotal = ref(0)
const eventsLoading = ref(false)
const eventsOffset = ref(0)
const eventsLimit = 20

async function fetchDetail(): Promise<ErrorGroupDetail | UnattributedErrorEvent> {
  if (isUnattributedScope) return fetchInstanceErrorGroup(errorId, 'unattributed')
  if (!isInstanceScope) return fetchErrorGroup(errorId)
  return fetchInstanceErrorGroup(errorId)
}

// A 503 from the unconfigured system database role is a normal install state,
// not a failure to retry: surface it as an explained, actionable empty state
// naming the missing configuration instead of the generic error alert.
const unattributedUnavailable = ref(false)

const { data: groupData, loading, error, load: loadDetail } = useDataFetch(
  () => {
    unattributedUnavailable.value = false
    return fetchDetail().then(
      d => ({ data: d }),
      e => {
        if (isUnattributedScope && isUnconfiguredSystemDatabaseError(e)) {
          unattributedUnavailable.value = true
        }
        return { error: { detail: `${t('views.AdminErrorDetailView.failed_to_load_error_group')} ${formatApiError(e)}` } }
      },
    )
  },
  { initialValue: null as ErrorGroupDetail | UnattributedErrorEvent | null }
)

const unattributedRecord = computed<UnattributedErrorEvent | null>(() =>
  isUnattributedScope && groupData.value ? (groupData.value as UnattributedErrorEvent) : null,
)
const group = computed<ErrorGroupDetail | null>(() =>
  !isUnattributedScope && groupData.value ? (groupData.value as ErrorGroupDetail) : null,
)
const sampleEvent = computed(() => group.value?.sample_event ?? null)
const unattributedRoute = computed(() => {
  const record = unattributedRecord.value as UnattributedErrorEvent
  const method = record.method
  return method ? `${method} ${record.route}` : record.route
})

// FAR-2304: one copy action for the canonical support reference. Built by the
// shared helper so it can never drift from the error list's reference.
const supportCopied = ref(false)

const supportReference = computed(() => {
  const g = group.value
  if (!g) return ''
  return buildErrorGroupSupportReference({
    groupId: g.id,
    fingerprint: g.fingerprint,
    level: g.level_peak,
    count: g.count,
    source: g.sample_event?.source ?? null,
  })
})

async function copySupportReference() {
  const text = supportReference.value
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    supportCopied.value = true
    setTimeout(() => { supportCopied.value = false }, 2000)
  } catch (e) {
    console.warn('Failed to copy support reference', e)
  }
}

watch(group, (g) => {
  if (g) assigneeId.value = g.assigned_to || ''
})

const backLinkTarget = computed(() => {
  if (isInstanceScope) return '/admin/errors?scope=instance'
  if (isUnattributedScope) return '/admin/errors?scope=unattributed'
  return '/admin/errors'
})

function goBack() {
  if (isInstanceScope) {
    router.push({ path: '/admin/errors', query: { scope: 'instance' } })
    return
  }
  if (isUnattributedScope) {
    router.push({ path: '/admin/errors', query: { scope: 'unattributed' } })
    return
  }
  router.push('/admin/errors')
}

async function updateStatus(status: string) {
  try {
    await updateErrorGroup(errorId, { status })
    await loadDetail()
  } catch (e: unknown) {
    error.value = `${t('views.AdminErrorDetailView.failed_to_update_status')} ${formatApiError(e)}`
  }
}

async function updateAssignee() {
  try {
    await updateErrorGroup(errorId, { assigned_to: assigneeId.value || undefined })
  } catch (e: unknown) {
    error.value = `${t('views.AdminErrorDetailView.failed_to_update_assignee')} ${formatApiError(e)}`
  }
}

async function loadEvents(offset?: number) {
  // Unattributed records are aggregates that store a bounded sample, not a
  // list of raw events, so there is nothing to fetch in that scope.
  if (isUnattributedScope) return
  eventsLoading.value = true
  if (offset !== undefined) eventsOffset.value = offset
  try {
    const data: ErrorEventListResponse = isInstanceScope
      ? await fetchInstanceErrorGroupEvents(errorId, { limit: eventsLimit, offset: eventsOffset.value })
      : await fetchErrorGroupEvents(errorId, { limit: eventsLimit, offset: eventsOffset.value })
    events.value = data.items
    eventsTotal.value = data.total
  } catch (e: unknown) {
    error.value = `${t('views.AdminErrorDetailView.failed_to_load_events')} ${formatApiError(e)}`
  } finally {
    eventsLoading.value = false
  }
}

async function loadUsers() {
  try {
    const { data, error } = await api.GET('/api/v1/admin/users')
    if (error) {
      console.warn('Failed to load users', error)
      return
    }
    if (data) {
      users.value = data.items
    }
  } catch (e) {
    console.warn('Failed to load users', e)
  }
}

void loadEvents(0)
// The assignee picker lives in the tenant-only actions card; the instance
// view is read-only, so skip the admin user lookup there entirely.
//
// FAR-2374: `GET /api/v1/admin/users` is admin-only. Firing it for a viewer
// only buys a 403 and an empty dropdown, so the lookup waits for the
// caller-scoped permission read to grant `errors.manage` — and never happens
// at all when it does not (a viewer's request is skipped, not attempted and
// swallowed).
watch(
  canManageErrors,
  (allowed) => {
    if (allowed && !isInstanceScope && !isUnattributedScope) void loadUsers()
  },
  { immediate: true },
)
</script>
