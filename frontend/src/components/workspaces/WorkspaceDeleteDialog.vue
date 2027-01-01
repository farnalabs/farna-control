<template>
  <FormDialog
    :open="open"
    :title="$t('views.WorkspacesView.delete_title', { name: workspace.name })"
    :description="$t('views.WorkspacesView.delete_description')"
    :confirm-text="$t('views.WorkspacesView.delete_submit')"
    :confirm-loading-text="$t('views.WorkspacesView.deleting')"
    :loading="deleting"
    :cancel-disabled="deleting"
    confirm-severity="danger"
    confirm-test-id="workspaces-delete-submit"
    cancel-test-id="workspaces-delete-cancel"
    @update:open="onOpenChange"
    @confirm="submit"
  >
    <div class="space-y-3">
      <p class="text-sm text-destructive-text" data-testid="workspaces-delete-warning">
        {{ $t('views.WorkspacesView.delete_warning', { name: workspace.name }) }}
      </p>
      <Notice
        v-if="blocked"
        variant="danger"
        live="polite"
        :icon="false"
        padding="sm"
        radius="lg"
        data-testid="workspaces-delete-blocked"
      >
        <p class="text-sm font-medium">
          <template v-if="blockedCount === null">
            {{ $t('views.WorkspacesView.delete_blocked_unknown') }}
          </template>
          <template v-else>
            {{ $t('views.WorkspacesView.delete_blocked', { count: blockedCount }, blockedCount) }}
          </template>
        </p>
        <RouterLink
          :to="`/pipelines?workspace_id=${encodeURIComponent(workspace.id)}`"
          class="mt-1 inline-block text-sm font-medium text-foreground underline"
          data-testid="workspaces-delete-blocked-link"
        >
          {{ $t('views.WorkspacesView.delete_blocked_link') }}
        </RouterLink>
      </Notice>
      <ErrorAlert
        v-if="error"
        compact
        :message="error"
        data-testid="workspaces-delete-error"
      />
    </div>
  </FormDialog>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import FormDialog from '../shared/FormDialog.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { getProblemCode } from '../../lib/api/apiError'
import { blockingPipelineCount } from '../../lib/api/workspaces'

const props = defineProps<{
  open: boolean
  workspace: { id: string; name: string; itemCount: number | null }
}>()

const emit = defineEmits<{
  'update:open': [value: boolean]
  deleted: [payload: { id: string; name: string }]
}>()

const deleting = ref(false)
const error = ref('')
const blocked = ref(false)
const blockedCount = ref<number | null>(null)

function onOpenChange(open: boolean | undefined): void {
  emit('update:open', Boolean(open))
}

async function submit(): Promise<void> {
  if (deleting.value) return
  error.value = ''
  blocked.value = false
  blockedCount.value = null
  deleting.value = true
  try {
    const result = await api.DELETE('/api/v1/workspaces/{workspace_id}', {
      params: { path: { workspace_id: props.workspace.id } },
    })
    if (result.error) {
      const problem: unknown = result.error
      if (getProblemCode(problem) === 'workspace_has_pipelines') {
        blocked.value = true
        blockedCount.value = blockingPipelineCount(problem, props.workspace.itemCount)
        return
      }
      error.value = formatApiError(problem)
      return
    }
    emit('deleted', { id: props.workspace.id, name: props.workspace.name })
  } catch (err) {
    error.value = formatApiError(err)
  } finally {
    deleting.value = false
  }
}
</script>
