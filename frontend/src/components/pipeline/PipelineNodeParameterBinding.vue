<template>
  <!-- Parameter Schema + Set. Presentation only: the editor owns the selected
       set, the override values and the writes (a set change reloads that set's
       values, an override edit updates the node payload, "save as new set"
       posts a new set), so every value arrives as an explicit prop and every
       edit leaves as an explicit event. -->
  <div v-if="paramSchema">
    <dt class="text-muted-foreground text-xs uppercase tracking-wider">{{ $t('views.PipelineEditorView.param_schema') }}</dt>
    <dd class="font-medium">{{ paramSchemaName }}</dd>
  </div>
  <div v-if="paramSchema">
    <dt class="text-muted-foreground text-xs uppercase tracking-wider">{{ $t('views.PipelineEditorView.param_set') }}</dt>
    <dd>
      <AppSelect
        :model-value="paramSetId ?? null"
        :label="$t('views.PipelineEditorView.param_set')"
        :disabled="readOnly"
        class="w-full"
        :options="paramSetOptions"
        option-label="label"
        option-value="value"
        @update:model-value="emit('param-set-id-change', $event)"
        data-testid="pipeline-node-param-set"
      >
        <template #option="{ option }">
          <span :data-value="option.value">{{ option.label }}</span>
        </template>
      </AppSelect>
    </dd>
  </div>
  <div v-if="paramSetId && overrideKeys.length > 0">
    <dt class="text-muted-foreground text-xs uppercase tracking-wider">{{ $t('views.PipelineEditorView.overrides') }}</dt>
    <dd class="space-y-2">
      <div v-for="pkey in overrideKeys" :key="pkey" class="flex flex-col gap-0.5">
        <label :for="'pipelineeditorview-override-' + pkey" class="text-xs text-muted-foreground">{{ paramDefLabel(pkey) }}</label>
        <textarea
          v-if="paramDefByKey(pkey)?.type === 'string' && paramDefByKey(pkey)?.multiline"
          :id="'pipelineeditorview-override-' + pkey"
          :value="overrides[pkey]"
          :readonly="readOnly"
          class="w-full rounded-lg border border-input bg-background px-2 py-1 text-xs"
          rows="2"
          @input="onTextInput(pkey, $event)"
        />
        <Input
          v-else-if="paramDefByKey(pkey)?.type === 'string'"
          :id="'pipelineeditorview-override-' + pkey"
          :model-value="overrides[pkey]"
          type="text"
          :readonly="readOnly"
          class="w-full rounded-lg border border-input bg-background px-2 py-1 text-xs"
          @update:model-value="emit('override-change', pkey, $event)"
        />
        <Input
          v-else-if="paramDefByKey(pkey)?.type === 'number'"
          :id="'pipelineeditorview-override-' + pkey"
          :model-value="overrides[pkey]"
          type="number"
          :disabled="readOnly"
          class="w-full rounded-lg border border-input bg-background px-2 py-1 text-xs"
          @update:model-value="emit('override-change', pkey, $event)"
        />
        <AppSelect
          v-else-if="paramDefByKey(pkey)?.type === 'boolean'"
          :id="'pipelineeditorview-override-' + pkey"
          :model-value="overrides[pkey] ?? null"
          :disabled="readOnly"
          class="w-full"
          size="small"
          :options="BOOLEAN_OVERRIDE_OPTIONS"
          option-label="label"
          option-value="value"
          :label="paramDefLabel(pkey)"
          @update:model-value="emit('override-change', pkey, $event)"
        >
          <template #option="{ option }">
            <span :data-value="option.value">{{ option.label }}</span>
          </template>
        </AppSelect>
        <AppSelect
          v-else-if="paramDefByKey(pkey)?.type === 'select'"
          :id="'pipelineeditorview-override-' + pkey"
          :model-value="overrides[pkey] ?? null"
          :disabled="readOnly"
          class="w-full"
          size="small"
          :options="selectOverrideOptions(pkey)"
          option-label="label"
          option-value="value"
          :label="paramDefLabel(pkey)"
          @update:model-value="emit('override-change', pkey, $event)"
        >
          <template #option="{ option }">
            <span :data-value="option.value">{{ option.label }}</span>
          </template>
        </AppSelect>
        <AppSelect
          v-else-if="paramDefByKey(pkey)?.type === 'model_backend_ref'"
          :id="'pipelineeditorview-override-' + pkey"
          :model-value="overrides[pkey] ?? null"
          :disabled="readOnly"
          class="w-full"
          size="small"
          :options="modelBackendOverrideOptions"
          option-label="label"
          option-value="value"
          :label="paramDefLabel(pkey)"
          @update:model-value="emit('override-change', pkey, $event)"
        >
          <template #option="{ option }">
            <span :data-value="option.value">{{ option.label }}</span>
          </template>
        </AppSelect>
        <AppSelect
          v-else-if="paramDefByKey(pkey)?.type === 'schema_ref'"
          :id="'pipelineeditorview-override-' + pkey"
          :model-value="overrides[pkey] ?? null"
          :disabled="readOnly"
          class="w-full"
          size="small"
          :options="schemaOverrideOptions"
          option-label="label"
          option-value="value"
          :label="paramDefLabel(pkey)"
          @update:model-value="emit('override-change', pkey, $event)"
        >
          <template #option="{ option }">
            <span :data-value="option.value">{{ option.label }}</span>
          </template>
        </AppSelect>
        <span v-else class="text-xs text-muted-foreground">—</span>
      </div>
      <Button
        v-if="!readOnly && canCreateParamSet"
        type="button"
        variant="action-link"
        size="xs"
        class="mt-1"
        data-testid="pipeline-save-param-set"
        @click="emit('save-new-set')"
      >
        {{ $t('views.PipelineEditorView.save_as_new_set') }}
      </Button>
    </dd>
  </div>
</template>

<script setup lang="ts">
import AppSelect from '../shared/AppSelect.vue'
import Button from '../ui/Button.vue'
import Input from '../ui/Input.vue'

// The node inspector's parameter-binding section, extracted from
// PipelineEditorView. The editor keeps the state and every write; this renders
// the schema name, the parameter-set selector and the per-node overrides.

defineProps<{
  /** The bound agent's parameter schema, when it has one. */
  paramSchema: any
  /** Display name of that schema. */
  paramSchemaName: string | undefined
  /** Options for the set selector ("no set" first). */
  paramSetOptions: Array<{ value: string | null; label: string }>
  /** The node's selected set id, or undefined for "no set". */
  paramSetId: string | undefined
  /** Keys of the overrides currently carried by the node. */
  overrideKeys: string[]
  /** Current override values, keyed by parameter name. */
  overrides: Record<string, any>
  /** Parameter definition for an override key (its type picks the control). */
  paramDefByKey: (key: string) => any
  /** Human label for an override key. */
  paramDefLabel: (key: string) => string
  /** Option list for a `select` parameter's override. */
  selectOverrideOptions: (key: string) => Array<{ value: string | null; label: string }>
  /** Option list for a `model_backend_ref` override. */
  modelBackendOverrideOptions: Array<{ value: string | null; label: string }>
  /** Option list for a `schema_ref` override. */
  schemaOverrideOptions: Array<{ value: string | null; label: string }>
  /** The editor is read-only (historic version, or a role without graph write). */
  readOnly: boolean
  /** The caller may create a parameter set from the current overrides. */
  canCreateParamSet: boolean
}>()

const emit = defineEmits<{
  'param-set-id-change': [value: unknown]
  'override-change': [key: string, value: unknown]
  'save-new-set': []
}>()

// Tri-state override control: the null entry is "no override", matching the
// `?? null` binding above; the editor maps that sentinel back to `undefined`.
const BOOLEAN_OVERRIDE_OPTIONS = [
  { value: null, label: '' },
  { value: true, label: 'true' },
  { value: false, label: 'false' },
]

/** A raw textarea has no `update:modelValue` event; surface its input value. */
function onTextInput(key: string, event: Event): void {
  emit('override-change', key, (event.target as HTMLTextAreaElement).value)
}
</script>

<style scoped>
/* The editor's own scoped `input/textarea/select { font-size: 1rem }` mobile
   rule cannot reach inside a child component's template, so the same touch
   target parity rule is repeated here rather than lost on extraction. */
@media (max-width: 767px) {
  input,
  textarea,
  select {
    font-size: 1rem;
  }
}
</style>
