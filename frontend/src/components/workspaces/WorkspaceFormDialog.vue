<template>
  <FormDialog
    :open="open"
    :title="workspace ? $t('views.WorkspacesView.edit_title') : $t('views.WorkspacesView.create_title')"
    :description="workspace ? $t('views.WorkspacesView.edit_description') : $t('views.WorkspacesView.create_description')"
    :confirm-text="workspace ? $t('views.WorkspacesView.save') : $t('views.WorkspacesView.create_submit')"
    :confirm-loading-text="$t('views.WorkspacesView.saving')"
    :loading="saving"
    :cancel-disabled="saving"
    :confirm-disabled="!canSubmit"
    confirm-test-id="workspaces-form-submit"
    cancel-test-id="workspaces-form-cancel"
    @update:open="onOpenChange"
    @confirm="submit"
  >
    <div class="space-y-4">
      <ErrorAlert
        v-if="error"
        compact
        :message="error"
        data-testid="workspaces-form-error"
      />
      <Field
        v-slot="{ id: fieldId }"
        :label="$t('views.WorkspacesView.field_name')"
        required
      >
        <Input
          :id="fieldId"
          v-model="name"
          class="w-full"
          autocomplete="off"
          data-testid="workspaces-form-name"
        />
      </Field>
      <Field
        v-slot="{ id: fieldId }"
        :label="$t('views.WorkspacesView.field_description')"
        :help="$t('views.WorkspacesView.field_description_help')"
      >
        <Textarea
          :id="fieldId"
          v-model="description"
          rows="3"
          class="w-full"
          data-testid="workspaces-form-description"
        />
      </Field>
      <Field
        v-slot="{ id, labelId }"
        :label="$t('views.WorkspacesView.field_visibility')"
        :help="$t('views.WorkspacesView.field_visibility_help')"
      >
        <RadioGroup
          v-model="visibility"
          :id="id"
          :options="visibilityOptions"
          :aria-labelledby="labelId"
          name="workspace-visibility"
          option-class="flex items-start gap-2"
          label-class="text-sm font-medium"
          description-class="block text-xs text-muted-foreground"
          data-testid="workspaces-visibility"
        />
      </Field>
    </div>
  </FormDialog>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import FormDialog from '../shared/FormDialog.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Field from '../ui/Field.vue'
import Input from '../ui/Input.vue'
import Textarea from '../ui/Textarea.vue'
import RadioGroup, { type RadioOption } from '../ui/RadioGroup.vue'
import { api } from '../../lib/api/client'
import type { components } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'

type WorkspaceItem = components['schemas']['WorkspaceResponse']

const props = defineProps<{
  open: boolean
  workspace: WorkspaceItem | null
}>()

const emit = defineEmits<{
  'update:open': [value: boolean]
  saved: [payload: { name: string; created: boolean }]
}>()

const { t } = useI18n()

const name = ref(props.workspace?.name ?? '')
const description = ref(props.workspace?.description ?? '')
const visibility = ref(props.workspace?.visibility ?? 'org')
const saving = ref(false)
const error = ref('')

const canSubmit = computed(() => name.value.trim().length > 0)
const visibilityOptions = computed<RadioOption[]>(() => [
  {
    value: 'org',
    label: t('views.WorkspacesView.visibility_org_option'),
    description: t('views.WorkspacesView.visibility_org_option_description'),
  },
  {
    value: 'team',
    label: t('views.WorkspacesView.visibility_team_option'),
    description: t('views.WorkspacesView.visibility_team_option_description'),
    badge: t('views.WorkspacesView.visibility_team_option_badge'),
    disabled: true,
  },
])

function onOpenChange(open: boolean | undefined): void {
  emit('update:open', Boolean(open))
}

async function submit(): Promise<void> {
  if (saving.value || !canSubmit.value) return
  error.value = ''
  saving.value = true
  try {
    const nameValue = name.value.trim()
    const descriptionValue = description.value.trim() || null
    const visibilityChanged = !props.workspace || visibility.value !== props.workspace.visibility
    const body = {
      name: nameValue,
      description: descriptionValue,
      ...(visibilityChanged ? { visibility: visibility.value } : {}),
    }
    let result
    if (props.workspace) {
      result = await api.PATCH('/api/v1/workspaces/{workspace_id}', {
        params: { path: { workspace_id: props.workspace.id } },
        body,
      })
    } else {
      result = await api.POST('/api/v1/workspaces', { body: { ...body, visibility: visibility.value } })
    }
    if (result.error) {
      error.value = formatApiError(result.error)
      return
    }
    const created = !props.workspace
    emit('update:open', false)
    emit('saved', { name: nameValue, created })
  } catch (err) {
    error.value = formatApiError(err)
  } finally {
    saving.value = false
  }
}
</script>
