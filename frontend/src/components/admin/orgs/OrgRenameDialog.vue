<template>
  <FormDialog
    :open="open"
    :title="$t('views.AdminSystemOrgsView.rename_dialog_title')"
    :description="$t('views.AdminSystemOrgsView.rename_dialog_description')"
    :confirm-text="$t('views.AdminSystemOrgsView.rename_submit')"
    :confirm-loading-text="$t('views.AdminSystemOrgsView.rename_submitting')"
    :loading="saving"
    :cancel-disabled="saving"
    :confirm-disabled="!canSubmit"
    confirm-test-id="admin-system-orgs-rename-submit"
    cancel-test-id="admin-system-orgs-rename-cancel"
    @update:open="onOpenChange"
    @confirm="submit"
  >
    <div class="space-y-4">
      <ErrorAlert
        v-if="error"
        compact
        :message="error"
        data-testid="admin-system-orgs-rename-error"
      />
      <Field :label="$t('views.AdminSystemOrgsView.field_name')">
        <Input
          v-model="name"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-rename-name"
        />
      </Field>
      <Field :label="$t('views.AdminSystemOrgsView.field_slug')">
        <Input
          v-model="slug"
          class="w-full"
          autocomplete="off"
          data-testid="admin-system-orgs-rename-slug"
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
  renamed: []
}>()

const { t } = useI18n()

const name = ref(props.org.name)
const slug = ref(props.org.slug)
const saving = ref(false)
const error = ref('')

watch(
  () => props.org,
  (org) => {
    name.value = org.name
    slug.value = org.slug
    error.value = ''
  },
)

const nameChanged = computed(() => name.value.trim() !== props.org.name)
const slugChanged = computed(() => slug.value.trim() !== props.org.slug)
const canSubmit = computed(() => {
  if (!nameChanged.value && !slugChanged.value) return false
  if (nameChanged.value && name.value.trim().length === 0) return false
  if (slugChanged.value && slug.value.trim().length === 0) return false
  return true
})

function onOpenChange(open: boolean | undefined): void {
  if (!saving.value) emit('update:open', Boolean(open))
}

async function submit(): Promise<void> {
  if (!canSubmit.value || saving.value) return
  error.value = ''
  saving.value = true
  try {
    throwOnError(
      await api.PATCH('/api/v1/admin/orgs/{org_id}', {
        params: { path: { org_id: props.org.id } },
        body: {
          name: nameChanged.value ? name.value.trim() : undefined,
          slug: slugChanged.value ? slug.value.trim() : undefined,
        },
      }),
    )
    emit('update:open', false)
    emit('renamed')
  } catch (err) {
    error.value = orgErrorMessage(err, t('views.AdminSystemOrgsView.request_failed'))
  } finally {
    saving.value = false
  }
}
</script>
