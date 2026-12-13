/**
 * The shared model-backend fields.
 *
 * This component renders the fields and nothing else: the FAR-2046 request rules
 * (base_url top-level, credential required on an endpoint change, conditional
 * allow_insecure_http) live once in `useModelBackendForm`, which the owner calls.
 *
 * The provider list is handed in by the owner (`provider-options`), never
 * fetched or hardcoded here, so the same fields serve the admin page's
 * established list and the onboarding wizard's curated presets. The API key
 * renders as a password with an explicit
 * reveal, carries `autocomplete="off"`, and is only ever held in the owner's
 * form state.
 *
 * `compact` is the onboarding-wizard shape: with a `summary` and
 * `v-model:collapsed` it shows a one-line summary plus a Change control while
 * collapsed. It starts expanded, so an owner with no existing backend simply
 * leaves `collapsed` unset.
 */
<template>
  <div v-if="isCollapsed" class="flex items-center justify-between gap-3 rounded-lg border bg-muted/30 px-3 py-2">
    <p class="text-sm text-foreground">{{ summary }}</p>
    <Button
      variant="secondary-text"
      size="sm"
      :data-testid="changeTestid"
      @click="collapsedModel = false"
    >
      {{ $t('components.ModelBackendFormFields.change') }}
    </Button>
  </div>
  <div v-else class="space-y-4">
    <Field :id="`${idBase}-name`" :label="$t('views.AdminModelBackendsView.name')">
      <Input
        :model-value="formData.name"
        type="text"
        :aria-label="$t('views.AdminModelBackendsView.name')"
        class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
        :placeholder="$t('views.AdminModelBackendsView.name_placeholder')"
        :data-testid="nameTestid"
        @update:model-value="value => emitUpdate({ name: String(value ?? '') })"
      />
    </Field>
    <Field :id="`${idBase}-display-name`" :label="$t('views.AdminModelBackendsView.display_name')">
      <Input
        :model-value="formData.display_name"
        type="text"
        :aria-label="$t('views.AdminModelBackendsView.display_name')"
        class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
        :placeholder="$t('views.AdminModelBackendsView.my_llm_backend')"
        :data-testid="displayNameTestid"
        @update:model-value="value => emitUpdate({ display_name: String(value ?? '') })"
      />
    </Field>
    <div v-if="mode === 'create'">
      <label :for="`${idBase}-provider`" class="mb-1 block text-sm font-medium">
        {{ $t('views.AdminModelBackendsView.provider') }}
      </label>
      <Select
        :aria-label="$t('views.AdminModelBackendsView.provider')"
        :input-id="`${idBase}-provider`"
        :model-value="formData.provider"
        :placeholder="$t('views.AdminModelBackendsView.provider_placeholder')"
        :data-testid="providerTestid"
        class="w-full"
        :options="providerOptions"
        option-label="label"
        option-value="value"
        @update:model-value="value => emitUpdate({ provider: String(value ?? '') })"
      >
        <template #option="{ option }">
          <span :data-value="option.value">{{ option.label }}</span>
        </template>
      </Select>
    </div>
    <Field :id="`${idBase}-model-id`" :label="$t('views.AdminModelBackendsView.model_id')">
      <Input
        :model-value="formData.model_id"
        type="text"
        :aria-label="$t('views.AdminModelBackendsView.model_id')"
        class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
        :placeholder="$t('views.AdminModelBackendsView.model_id_placeholder')"
        :data-testid="modelIdTestid"
        @update:model-value="value => emitUpdate({ model_id: String(value ?? '') })"
      />
    </Field>
    <div v-if="showBaseUrl">
      <Field
        :id="`${idBase}-base-url`"
        :label="$t('views.AdminModelBackendsView.base_url')"
        :help="$t('views.AdminModelBackendsView.base_url_help')"
      >
        <Input
          :model-value="formData.base_url"
          type="url"
          :aria-label="$t('views.AdminModelBackendsView.base_url')"
          class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
          :placeholder="$t('views.AdminModelBackendsView.base_url_placeholder')"
          :data-testid="baseUrlTestid"
          @update:model-value="value => emitUpdate({ base_url: String(value ?? '') })"
        />
      </Field>
      <Checkbox
        :model-value="formData.allow_insecure_http"
        class="mt-2 flex items-center gap-2 text-xs text-muted-foreground"
        control-class="h-4 w-4 rounded border-input"
        :data-testid="allowInsecureHttpTestid"
        @update:model-value="value => emitUpdate({ allow_insecure_http: Boolean(value) })"
      >
        <span>{{ $t('views.AdminModelBackendsView.allow_insecure_http') }}</span>
      </Checkbox>
      <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.AdminModelBackendsView.allow_insecure_http_help') }}</p>
    </div>
    <Field
      :id="`${idBase}-api-key`"
      :label="mode === 'edit'
        ? $t('views.AdminModelBackendsView.api_key_leave_blank_to_keep_existing')
        : $t('views.AdminModelBackendsView.api_key')"
    >
      <div class="flex items-center gap-2">
        <Input
          :model-value="formData.api_key"
          :type="apiKeyRevealed ? 'text' : 'password'"
          autocomplete="off"
          :aria-label="mode === 'edit'
            ? $t('views.AdminModelBackendsView.api_key_leave_blank_to_keep_existing')
            : $t('views.AdminModelBackendsView.api_key')"
          class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
          :placeholder="mode === 'edit'
            ? $t('views.AdminModelBackendsView.enter_new_key_to_replace')
            : $t('views.AdminModelBackendsView.api_key_placeholder')"
          :data-testid="apiKeyTestid"
          @update:model-value="value => emitUpdate({ api_key: String(value ?? '') })"
        />
        <Button
          variant="secondary-text"
          size="sm"
          :aria-pressed="apiKeyRevealed"
          :aria-label="apiKeyRevealed
            ? $t('components.ModelBackendFormFields.hide_api_key')
            : $t('components.ModelBackendFormFields.show_api_key')"
          :data-testid="apiKeyRevealTestid"
          @click="apiKeyRevealed = !apiKeyRevealed"
        >
          {{ apiKeyRevealed
            ? $t('components.ModelBackendFormFields.hide_api_key')
            : $t('components.ModelBackendFormFields.show_api_key') }}
        </Button>
      </div>
    </Field>
    <Field :id="`${idBase}-params`" :label="$t('views.AdminModelBackendsView.default_params_json')">
      <Textarea
        :model-value="formData.default_params"
        rows="4"
        :aria-label="$t('views.AdminModelBackendsView.default_params_json')"
        class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-sm"
        :placeholder="mode === 'create'
          ? $t('views.AdminModelBackendsView.default_params_placeholder')
          : undefined"
        :data-testid="defaultParamsTestid"
        @update:model-value="value => emitUpdate({ default_params: String(value ?? '') })"
      />
    </Field>
    <div>
      <label :for="`${idBase}-visibility`" class="mb-1 block text-sm font-medium">
        {{ $t('views.AdminModelBackendsView.visibility') }}
      </label>
      <Select
        :aria-label="$t('views.AdminModelBackendsView.visibility')"
        :input-id="`${idBase}-visibility`"
        :model-value="formData.visibility"
        :placeholder="$t('views.AdminModelBackendsView.visibility_placeholder')"
        :data-testid="visibilityTestid"
        class="w-full"
        :options="visibilityOptions"
        option-label="label"
        option-value="value"
        @update:model-value="value => emitUpdate({ visibility: String(value ?? '') })"
      >
        <template #option="{ option }">
          <span :data-value="option.value">{{ option.label }}</span>
        </template>
      </Select>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../ui/Button.vue'
import Checkbox from '../ui/Checkbox.vue'
import Field from '../ui/Field.vue'
import Input from '../ui/Input.vue'
import Textarea from '../ui/Textarea.vue'
import Select from '../shared/AppSelect.vue'
import type {
  ModelBackendFormMode,
  ModelBackendFormState,
  ProviderOption,
} from '../../composables/useModelBackendForm'

const props = withDefaults(defineProps<{
  formData: ModelBackendFormState
  mode: ModelBackendFormMode
  providerOptions: ProviderOption[]
  showBaseUrl: boolean
  compact?: boolean
  summary?: string | null
  idPrefix?: string
  nameTestid?: string
  displayNameTestid?: string
  providerTestid?: string
  modelIdTestid?: string
  baseUrlTestid?: string
  allowInsecureHttpTestid?: string
  apiKeyTestid?: string
  defaultParamsTestid?: string
  visibilityTestid?: string
  apiKeyRevealTestid?: string
  changeTestid?: string
}>(), {
  compact: false,
  summary: null,
  idPrefix: 'model-backend',
  apiKeyRevealTestid: 'model-backend-api-key-reveal',
  changeTestid: 'model-backend-change',
})

const collapsedModel = defineModel<boolean>('collapsed', { default: false })

const emit = defineEmits<{
  (e: 'update', patch: Partial<ModelBackendFormState>): void
}>()

const { t } = useI18n()

const apiKeyRevealed = ref(false)

const idBase = computed(() => `${props.idPrefix}-${props.mode}`)

const isCollapsed = computed(
  () => Boolean(props.compact) && Boolean(props.summary) && collapsedModel.value,
)

const visibilityOptions = computed(() => [
  { value: 'org', label: t('views.AdminModelBackendsView.visibility_org') },
  { value: 'private', label: t('views.AdminModelBackendsView.visibility_private') },
])

function emitUpdate(patch: Partial<ModelBackendFormState>): void {
  emit('update', patch)
}
</script>
