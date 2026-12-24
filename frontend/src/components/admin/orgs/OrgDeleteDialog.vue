<template>
  <FormDialog
    :open="open"
    :title="$t('views.AdminSystemOrgsView.delete_dialog_title')"
    :confirm-text="$t('views.AdminSystemOrgsView.delete_submit')"
    :confirm-loading-text="$t('views.AdminSystemOrgsView.deleting')"
    :loading="deleting"
    :cancel-disabled="deleting"
    :confirm-disabled="!confirmed"
    confirm-severity="danger"
    confirm-test-id="admin-system-orgs-delete-submit"
    cancel-test-id="admin-system-orgs-delete-cancel"
    @update:open="onOpenChange"
    @confirm="submit"
  >
    <div class="space-y-4">
      <p class="text-sm text-destructive-text" data-testid="admin-system-orgs-delete-warning">
        {{ $t('views.AdminSystemOrgsView.delete_warning') }}
      </p>
      <p class="text-sm">
        {{ $t('views.AdminSystemOrgsView.delete_instruction') }}
        <code class="rounded bg-muted px-1.5 py-0.5 font-mono text-sm" data-testid="admin-system-orgs-delete-slug-value">{{ org.slug }}</code>
      </p>
      <ErrorAlert
        v-if="error"
        compact
        :message="error"
        data-testid="admin-system-orgs-delete-error"
      />
      <Field
        :label="$t('views.AdminSystemOrgsView.delete_slug_label')"
        :help="$t('views.AdminSystemOrgsView.delete_type_slug_hint', { slug: org.slug })"
      >
        <Input
          v-model="typedSlug"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-delete-slug-input"
        />
      </Field>
    </div>
  </FormDialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import FormDialog from '../../shared/FormDialog.vue'
import ErrorAlert from '../../shared/ErrorAlert.vue'
import Field from '../../ui/Field.vue'
import Input from '../../ui/Input.vue'
import { api } from '../../../lib/api/client'
import { throwOnError } from '../../../lib/api/formatError'
import { orgErrorMessage, type OrgListItem } from './types'

const props = defineProps<{
  open: boolean
  org: Pick<OrgListItem, 'id' | 'name' | 'slug'>
}>()
const emit = defineEmits<{
  'update:open': [value: boolean]
  deleted: [orgId: string]
}>()

const { t } = useI18n()

const typedSlug = ref('')
const deleting = ref(false)
const error = ref('')

watch(
  () => props.org.id,
  () => {
    typedSlug.value = ''
    error.value = ''
  },
)

const confirmed = computed(() => typedSlug.value === props.org.slug)

function onOpenChange(open: boolean | undefined): void {
  if (!deleting.value) emit('update:open', Boolean(open))
}

async function submit(): Promise<void> {
  if (!confirmed.value || deleting.value) return
  error.value = ''
  deleting.value = true
  try {
    throwOnError(
      await api.DELETE('/api/v1/admin/orgs/{org_id}', {
        params: { path: { org_id: props.org.id } },
      }),
    )
    emit('update:open', false)
    emit('deleted', props.org.id)
  } catch (err) {
    error.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    deleting.value = false
  }
}
</script>
