<template>
  <FormDialog
    :open="open"
    :title="$t('views.AdminSystemOrgsView.create_dialog_title')"
    :description="$t('views.AdminSystemOrgsView.create_dialog_description')"
    :confirm-text="$t('views.AdminSystemOrgsView.create_submit')"
    :confirm-loading-text="$t('views.AdminSystemOrgsView.create_submitting')"
    :loading="saving"
    :cancel-disabled="saving"
    :confirm-disabled="!canSubmit"
    confirm-test-id="admin-system-orgs-create-submit"
    cancel-test-id="admin-system-orgs-create-cancel"
    @update:open="onOpenChange"
    @confirm="submit"
  >
    <div class="space-y-4">
      <ErrorAlert
        v-if="error"
        compact
        :message="error"
        data-testid="admin-system-orgs-create-error"
      />
      <Field :label="$t('views.AdminSystemOrgsView.field_name')" required>
        <Input
          v-model="name"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-create-name"
        />
      </Field>
      <Field :label="$t('views.AdminSystemOrgsView.field_slug')" required>
        <Input
          v-model="slug"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-create-slug"
        />
      </Field>
      <Field
        :label="$t('views.AdminSystemOrgsView.field_plan')"
        :help="$t('views.AdminSystemOrgsView.field_plan_help')"
      >
        <Input
          v-model="planId"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-create-plan"
        />
      </Field>
    </div>
  </FormDialog>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import FormDialog from '../../shared/FormDialog.vue'
import ErrorAlert from '../../shared/ErrorAlert.vue'
import Field from '../../ui/Field.vue'
import Input from '../../ui/Input.vue'
import { api } from '../../../lib/api/client'
import { throwOnError } from '../../../lib/api/formatError'
import { orgErrorMessage } from './types'

defineProps<{ open: boolean }>()
const emit = defineEmits<{
  'update:open': [value: boolean]
  created: []
}>()

const { t } = useI18n()

const name = ref('')
const slug = ref('')
const planId = ref('')
const saving = ref(false)
const error = ref('')

const canSubmit = computed(() => name.value.trim().length > 0 && slug.value.trim().length > 0)

function onOpenChange(open: boolean | undefined): void {
  if (!saving.value) emit('update:open', Boolean(open))
}

async function submit(): Promise<void> {
  if (!canSubmit.value || saving.value) return
  error.value = ''
  saving.value = true
  try {
    throwOnError(
      await api.POST('/api/v1/admin/orgs', {
        body: {
          name: name.value.trim(),
          slug: slug.value.trim(),
          plan_id: planId.value.trim() || null,
        },
      }),
    )
    emit('update:open', false)
    emit('created')
  } catch (err) {
    error.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    saving.value = false
  }
}
</script>
