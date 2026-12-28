<template>
  <section v-if="error || openCount > 0 || acknowledgedCount > 0" id="scim-sync" class="page-wide" data-testid="scim-sync-panel">
    <ErrorAlert v-if="error" :message="error" :on-retry="load" />
    <Notice v-else :variant="openCount > 0 ? 'warning' : 'info'" :title="$t('components.ScimRejectedWritesPanel.title', { count: openCount })">
      <p class="mt-1">{{ $t('components.ScimRejectedWritesPanel.advice') }}</p>
      <ErrorAlert v-if="ackError" class="mt-2" :message="ackError" />
      <p v-if="skipped > 0" class="mt-2 text-xs" role="status" data-testid="scim-sync-skipped">
        {{ $t('components.ScimRejectedWritesPanel.skipped', { count: skipped }) }}
      </p>
      <ul class="mt-2 space-y-2">
        <li v-for="item in items" :key="item.id" class="flex flex-wrap items-start justify-between gap-2" data-testid="scim-sync-item">
          <div class="min-w-0">
            <p class="font-medium break-all">{{ heading(item) }}</p>
            <p class="text-xs">{{ summary(item) }}</p>
            <p class="text-xs break-all">{{ item.detail }}</p>
          </div>
          <Button
            v-if="!item.acknowledged_at"
            :aria-label="$t('components.ScimRejectedWritesPanel.acknowledgeNamed', { name: heading(item) })"
            :disabled="busy"
            data-testid="scim-sync-acknowledge"
            @click="acknowledge(item)"
          >
            {{ $t('components.ScimRejectedWritesPanel.acknowledge') }}
          </Button>
        </li>
      </ul>
      <p v-if="total > items.length" class="mt-2 text-xs">
        {{ $t('components.ScimRejectedWritesPanel.more', { count: total - items.length }) }}
      </p>
      <div class="mt-2 flex flex-wrap gap-2">
        <Button v-if="openItems.length > 1" variant="secondary" :disabled="busy" data-testid="scim-sync-acknowledge-all" @click="showConfirm = true">
          {{ $t('components.ScimRejectedWritesPanel.acknowledgeShown', { count: openItems.length }) }}
        </Button>
        <Button v-if="acknowledgedCount > 0" variant="link" :aria-pressed="showHistory" data-testid="scim-sync-history" @click="toggleHistory">
          {{ $t(showHistory ? 'components.ScimRejectedWritesPanel.hideHistory' : 'components.ScimRejectedWritesPanel.showHistory') }}
        </Button>
      </div>
    </Notice>
    <FormDialog
      v-model:open="showConfirm"
      :title="$t('components.ScimRejectedWritesPanel.confirmTitle', { count: openItems.length })"
      :description="$t('components.ScimRejectedWritesPanel.confirmAdvice')"
      :confirm-text="$t('components.ScimRejectedWritesPanel.acknowledgeShown', { count: openItems.length })"
      confirm-test-id="scim-sync-confirm"
      @confirm="acknowledgeShown"
    />
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useApi } from '../composables/useApi'
import { useDataFetch } from '../composables/useDataFetch'
import { formatApiError } from '../lib/api/formatError'
import { formatDateShortWithTime } from '../lib/formatDate'
import type { components } from '../lib/api/client'
import Button from './ui/Button.vue'
import ErrorAlert from './shared/ErrorAlert.vue'
import FormDialog from './shared/FormDialog.vue'
import Notice from './shared/Notice.vue'

type RejectedWrite = components['schemas']['ScimRejectedWriteResponse']
type RejectedWriteList = components['schemas']['ScimRejectedWriteListResponse']

const BASE_URL = '/api/v1/admin/scim/rejected-writes'

const { get, post } = useApi()
const { t } = useI18n()

const showHistory = ref(false)

const { data, error, load } = useDataFetch(
  () => get<RejectedWriteList>(showHistory.value ? `${BASE_URL}?include_acknowledged=true` : BASE_URL).then(d => ({ data: d })),
  { initialValue: { items: [], total: 0, open_count: 0, acknowledged_count: 0 } as RejectedWriteList },
)

const items = computed(() => data.value.items)
const total = computed(() => data.value.total)
const openCount = computed(() => data.value.open_count)
const acknowledgedCount = computed(() => data.value.acknowledged_count)
const openItems = computed(() => items.value.filter(item => !item.acknowledged_at))

const busy = ref(false)
const ackError = ref('')
const skipped = ref(0)
const showConfirm = ref(false)

function heading(item: RejectedWrite): string {
  if (item.kind !== 'resource') return t(`components.ScimRejectedWritesPanel.kind.${item.kind}`)
  const name = item.resource_name || item.user_name || item.display_name || item.external_id || item.resource_id || '—'
  return `${t(`components.ScimRejectedWritesPanel.resource.${item.resource_type}`)}: ${name}`
}

function summary(item: RejectedWrite): string {
  const when = formatDateShortWithTime(item.last_failed_at)
  const failure = item.resource_type === 'Directory'
    ? t('components.ScimRejectedWritesPanel.surfaceFailure', { status: item.status_code, when })
    : t('components.ScimRejectedWritesPanel.failure', { method: item.method, status: item.status_code, count: item.failure_count, when })
  if (!item.acknowledged_at) return failure
  return `${failure} ${t('components.ScimRejectedWritesPanel.acknowledged', { when: formatDateShortWithTime(item.acknowledged_at) })}`
}

async function submit(url: string, body: unknown) {
  busy.value = true
  ackError.value = ''
  skipped.value = 0
  try {
    const result = await post<{ skipped?: number }>(url, body)
    skipped.value = result?.skipped ?? 0
  } catch (err) {
    ackError.value = formatApiError(err)
  }
  // Reload either way: a 409 means the warning changed since it was read.
  await load()
  busy.value = false
}

function acknowledge(item: RejectedWrite) {
  return submit(`${BASE_URL}/${item.id}/acknowledge`, { revision: item.revision })
}

function acknowledgeShown() {
  showConfirm.value = false
  return submit(`${BASE_URL}/acknowledge`, { items: openItems.value.map(({ id, revision }) => ({ id, revision })) })
}

async function toggleHistory() {
  showHistory.value = !showHistory.value
  await load()
}
</script>
