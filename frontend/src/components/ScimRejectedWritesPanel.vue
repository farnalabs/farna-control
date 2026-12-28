<template>
  <section v-if="error || items.length > 0" id="scim-sync" class="page-wide" data-testid="scim-sync-panel">
    <ErrorAlert v-if="error" :message="error" :on-retry="load" />
    <Notice v-else variant="warning" :title="$t('components.ScimRejectedWritesPanel.title', { count: openCount })">
      <p class="mt-1">{{ $t('components.ScimRejectedWritesPanel.advice') }}</p>
      <ErrorAlert v-if="ackError" class="mt-2" :message="ackError" />
      <ul class="mt-2 space-y-2">
        <li v-for="item in items" :key="item.id" class="flex flex-wrap items-start justify-between gap-2" data-testid="scim-sync-item">
          <div class="min-w-0">
            <p class="font-medium break-all">
              {{ $t(`components.ScimRejectedWritesPanel.resource.${item.resource_type}`) }}: {{ label(item) }}
            </p>
            <p class="text-xs">
              {{ $t('components.ScimRejectedWritesPanel.failure', { method: item.method, status: item.status_code, count: item.failure_count, when: formatDateShortWithTime(item.last_failed_at) }) }}
            </p>
            <p class="text-xs break-all">{{ item.detail }}</p>
          </div>
          <Button :disabled="busyId !== null" data-testid="scim-sync-acknowledge" @click="acknowledge(item)">
            {{ $t('components.ScimRejectedWritesPanel.acknowledge') }}
          </Button>
        </li>
      </ul>
      <p v-if="openCount > items.length" class="mt-2 text-xs">
        {{ $t('components.ScimRejectedWritesPanel.more', { count: openCount - items.length }) }}
      </p>
    </Notice>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useApi } from '../composables/useApi'
import { useDataFetch } from '../composables/useDataFetch'
import { formatApiError } from '../lib/api/formatError'
import { formatDateShortWithTime } from '../lib/formatDate'
import type { components } from '../lib/api/client'
import Button from './ui/Button.vue'
import ErrorAlert from './shared/ErrorAlert.vue'
import Notice from './shared/Notice.vue'

type RejectedWrite = components['schemas']['ScimRejectedWriteResponse']
type RejectedWriteList = components['schemas']['ScimRejectedWriteListResponse']

const BASE_URL = '/api/v1/admin/scim/rejected-writes'

const { get, post } = useApi()

const { data, error, load } = useDataFetch(
  () => get<RejectedWriteList>(BASE_URL).then(d => ({ data: d })),
  { initialValue: { items: [], total: 0, open_count: 0 } as RejectedWriteList },
)

const items = computed(() => data.value.items)
const openCount = computed(() => data.value.open_count)

const busyId = ref<string | null>(null)
const ackError = ref('')

function label(item: RejectedWrite): string {
  return item.resource_name || item.user_name || item.display_name || item.external_id || item.resource_id || '—'
}

async function acknowledge(item: RejectedWrite) {
  busyId.value = item.id
  ackError.value = ''
  try {
    await post(`${BASE_URL}/${item.id}/acknowledge`, { revision: item.revision })
  } catch (err) {
    ackError.value = formatApiError(err)
  }
  // Reload either way: a 409 means the warning changed since it was read.
  await load()
  busyId.value = null
}
</script>
