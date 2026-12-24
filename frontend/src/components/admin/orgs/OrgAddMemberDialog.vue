<template>
  <FormDialog
    :open="open"
    :title="$t('views.AdminSystemOrgsView.add_member_dialog_title')"
    :description="$t('views.AdminSystemOrgsView.add_member_dialog_description')"
    :confirm-text="$t('views.AdminSystemOrgsView.add_member_submit')"
    :confirm-loading-text="$t('views.AdminSystemOrgsView.add_member_submitting')"
    :loading="saving"
    :cancel-disabled="saving"
    :confirm-disabled="!canSubmit"
    confirm-test-id="admin-system-orgs-add-member-submit"
    cancel-test-id="admin-system-orgs-add-member-cancel"
    @update:open="onOpenChange"
    @confirm="submit"
  >
    <div class="space-y-4">
      <ErrorAlert
        v-if="error"
        compact
        :message="error"
        data-testid="admin-system-orgs-add-member-error"
      />
      <Field :label="$t('views.AdminSystemOrgsView.field_email')" required>
        <Input
          v-model="email"
          type="email"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-add-member-email"
        />
      </Field>
      <Field :label="$t('views.AdminSystemOrgsView.field_display_name')" required>
        <Input
          v-model="displayName"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-add-member-display-name"
        />
      </Field>
      <Field :label="$t('views.AdminSystemOrgsView.field_password')" required>
        <Input
          v-model="password"
          type="password"
          class="w-full"
          autocomplete="new-password"
          data-testid="admin-system-orgs-add-member-password"
        />
      </Field>
      <Field :label="$t('views.AdminSystemOrgsView.field_role')">
        <select
          v-model="role"
          :aria-label="$t('views.AdminSystemOrgsView.field_role')"
          class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
          data-testid="admin-system-orgs-add-member-role"
        >
          <option v-for="r in ORG_ROLES" :key="r" :value="r">{{ roleLabels[r] }}</option>
        </select>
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
import { ORG_ROLES, orgErrorMessage } from './types'

const props = defineProps<{
  open: boolean
  orgId: string
}>()
const emit = defineEmits<{
  'update:open': [value: boolean]
  added: []
}>()

const { t } = useI18n()

const email = ref('')
const displayName = ref('')
const password = ref('')
const role = ref('runner')
const saving = ref(false)
const error = ref('')

const roleLabels = computed<Record<string, string>>(() => ({
  admin: t('views.AdminSystemOrgsView.role_admin'),
  operator: t('views.AdminSystemOrgsView.role_operator'),
  runner: t('views.AdminSystemOrgsView.role_runner'),
  viewer: t('views.AdminSystemOrgsView.role_viewer'),
}))

const canSubmit = computed(
  () => email.value.trim().length > 0 && displayName.value.trim().length > 0 && password.value.length > 0,
)

function onOpenChange(open: boolean | undefined): void {
  if (!saving.value) emit('update:open', Boolean(open))
}

async function submit(): Promise<void> {
  if (!canSubmit.value || saving.value) return
  error.value = ''
  saving.value = true
  try {
    throwOnError(
      await api.POST('/api/v1/admin/orgs/{org_id}/users', {
        params: { path: { org_id: props.orgId } },
        body: {
          email: email.value.trim(),
          display_name: displayName.value.trim(),
          password: password.value,
          org_role: role.value,
        },
      }),
    )
    emit('update:open', false)
    emit('added')
  } catch (err) {
    error.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    saving.value = false
  }
}
</script>
