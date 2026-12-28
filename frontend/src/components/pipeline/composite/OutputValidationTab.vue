<script setup lang="ts">
import { ref, computed } from "vue";
import Button from 'primevue/button'
import InputText from 'primevue/inputtext'
import Select from '../../shared/AppSelect.vue'
import Badge from '../../ui/Badge.vue'

interface CheckConfig {
  id: string;
  name: string;
  type: "regex" | "json_schema" | "model_judge";
  config: Record<string, unknown>;
  failure_behaviour: "retry" | "block" | "warn";
}

const props = defineProps<{
  checkDefinitions: CheckConfig[];
  maxValidationRetries: number;
}>();

const emit = defineEmits<{
  (e: "update:checkDefinitions", val: CheckConfig[]): void;
  (e: "update:maxValidationRetries", val: number): void;
}>();

const localRetries = ref(props.maxValidationRetries);

function addCheck() {
  const newCheck: CheckConfig = {
    id: crypto.randomUUID(),
    name: "",
    type: "regex",
    config: { field: "", pattern: "" },
    failure_behaviour: "retry",
  };
  emit("update:checkDefinitions", [...props.checkDefinitions, newCheck]);
}

function removeCheck(id: string) {
  emit(
    "update:checkDefinitions",
    props.checkDefinitions.filter((e) => e.id !== id),
  );
}

function updateCheck(id: string, patch: Partial<CheckConfig>) {
  emit(
    "update:checkDefinitions",
    props.checkDefinitions.map((e) => (e.id === id ? { ...e, ...patch } : e)),
  );
}

function updateConfig(id: string, configPatch: Record<string, unknown>) {
  emit(
    "update:checkDefinitions",
    props.checkDefinitions.map((e) =>
      e.id === id ? { ...e, config: { ...e.config, ...configPatch } } : e,
    ),
  );
}

function handleSchemaChange(e: Event, checkDefId: string) {
  try {
    updateConfig(checkDefId, {
      schema: JSON.parse((e.target as HTMLTextAreaElement).value),
    });
  } catch {
    console.warn("Invalid JSON schema, keeping current value");
  }
}

function updateRetries(e: Event) {
  const target = e.target as HTMLInputElement;
  const val = Number.parseInt(target.value, 10);
  if (!Number.isNaN(val)) {
    localRetries.value = val;
    emit("update:maxValidationRetries", val);
  }
}

const checkCount = computed(() => props.checkDefinitions.length);
</script>

<template>
  <div class="space-y-4">
    <div class="flex items-center justify-between">
      <span class="text-sm font-medium">{{ $t('components.pipeline.composite.OutputValidationTab.output_validation') }}</span>
      <Badge variant="neutral" class="border border-border text-xs">
        {{ checkCount }} check{{ checkCount === 1 ? "" : "s" }} configured
      </Badge>
    </div>

    <div
      v-if="checkCount === 0"
      class="rounded-lg border border-dashed border-muted-foreground/30 p-6 text-center text-sm text-muted-foreground"
    >
      No output validation checks configured.
    </div>

    <div
      v-for="(checkDef, idx) in checkDefinitions"
      :key="checkDef.id"
      class="rounded-lg border border-border bg-card p-4 space-y-3"
    >
      <div class="flex items-center justify-between">
        <span
          class="text-xs font-semibold uppercase tracking-wide text-muted-foreground"
        >
          Check #{{ idx + 1 }}
        </span>
        <button type="button"
          class="text-xs text-destructive hover:underline"
          @click="removeCheck(checkDef.id)"
        >
          Remove
        </button>
      </div>

      <div class="grid grid-cols-2 gap-3">
        <div class="space-y-1">
          <span class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.name') }}</span>
          <InputText
            :model-value="checkDef.name"
            :placeholder="$t('components.pipeline.composite.OutputValidationTab.check_name')"
            @update:model-value="
              (val: string | undefined) =>
                updateCheck(checkDef.id, { name: String(val ?? '') })
            "
          />
        </div>
        <div class="space-y-1">
          <span class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.type') }}</span>
          <Select
  aria-label="Check type"
  :model-value="checkDef.type"
  @update:model-value="(val) => updateCheck(checkDef.id, {type: val as CheckConfig['type']})"
  placeholder="Select type"
  class="h-8 w-full"
  :options="[{ value: 'regex', label: $t('components.pipeline.composite.OutputValidationTab.regex') }, { value: 'json_schema', label: $t('components.pipeline.composite.OutputValidationTab.json_schema') }, { value: 'model_judge', label: $t('components.pipeline.composite.OutputValidationTab.model_judge') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
        </div>
      </div>

      <div class="space-y-1">
        <span class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.failure_behaviour') }}</span>
        <Select
  aria-label="Failure behaviour"
  :model-value="checkDef.failure_behaviour"
  @update:model-value="(val) => updateCheck(checkDef.id, {failure_behaviour: val as CheckConfig['failure_behaviour']})"
  placeholder="Select behaviour"
  class="h-8 w-full"
  :options="[{ value: 'retry', label: $t('components.pipeline.composite.OutputValidationTab.retry') }, { value: 'block', label: $t('components.pipeline.composite.OutputValidationTab.block') }, { value: 'warn', label: $t('components.pipeline.composite.OutputValidationTab.warn') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
      </div>

      <template v-if="checkDef.type === 'regex'">
        <div class="space-y-1">
          <span class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.field') }}</span>
          <InputText
            :model-value="String(checkDef.config.field ?? '')"
            :placeholder="$t('components.pipeline.composite.OutputValidationTab.output_field_name')"
            @update:model-value="
              (val: string | undefined) =>
                updateConfig(checkDef.id, { field: String(val ?? '') })
            "
          />
        </div>
        <div class="space-y-1">
          <label for="outputvalidationtab-field-4" class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.pattern') }}</label>
          <textarea id="outputvalidationtab-field-4"
            :value="String(checkDef.config.pattern ?? '')"
            class="bg-background border-input focus-visible:border-ring h-20 w-full rounded-lg border px-2.5 py-1.5 text-sm font-mono resize-none outline-none"
            :placeholder="$t('components.pipeline.composite.OutputValidationTab.regex_pattern')"
            @change="
              (e: Event) =>
                updateConfig(checkDef.id, {
                  pattern: (e.target as HTMLTextAreaElement).value,
                })
            "
          />
        </div>
      </template>

      <template v-else-if="checkDef.type === 'json_schema'">
        <div class="space-y-1">
          <span class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.field_optional') }}</span>
          <InputText
            :model-value="String(checkDef.config.field ?? '')"
            placeholder="output field name (leave blank for entire output)"
            @update:model-value="
              (val: string | undefined) =>
                updateConfig(checkDef.id, { field: String(val ?? '') })
            "
          />
        </div>
        <div class="space-y-1">
          <label for="outputvalidationtab-field-3" class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.schema_json') }}</label>
          <textarea id="outputvalidationtab-field-3"
            :value="JSON.stringify(checkDef.config.schema ?? {}, null, 2)"
            class="bg-background border-input focus-visible:border-ring h-28 w-full rounded-lg border px-2.5 py-1.5 text-sm font-mono resize-none outline-none"
            placeholder='{ "type": "object", "properties": { ... } }'
            @change="(e: Event) => handleSchemaChange(e, checkDef.id)"
          />
        </div>
      </template>

      <template v-else-if="checkDef.type === 'model_judge'">
        <div class="space-y-1">
          <label for="outputvalidationtab-field-2" class="text-xs text-muted-foreground">{{ $t('components.pipeline.composite.OutputValidationTab.rubric') }}</label>
          <textarea id="outputvalidationtab-field-2"
            :value="String(checkDef.config.rubric ?? '')"
            class="bg-background border-input focus-visible:border-ring h-20 w-full rounded-lg border px-2.5 py-1.5 text-sm resize-none outline-none"
            placeholder="Describe what constitutes a passing evaluation"
            @change="
              (e: Event) =>
                updateConfig(checkDef.id, {
                  rubric: (e.target as HTMLTextAreaElement).value,
                })
            "
          />
        </div>
      </template>
    </div>

    <Button severity="secondary" outlined size="small" class="w-full" @click="addCheck">
      + Add Check Definition
    </Button>

    <div class="pt-2 space-y-1">
      <label for="outputvalidationtab-field-1" class="text-xs text-muted-foreground">
        Max Validation Retries: {{ localRetries }}
      </label>
      <div class="flex items-center gap-3">
        <span class="text-xs text-muted-foreground">0</span>
        <input id="outputvalidationtab-field-1"
          type="range"
          min="0"
          max="5"
          step="1"
          :value="localRetries"
          class="h-2 w-full cursor-pointer appearance-none rounded-lg bg-muted accent-node-port"
          aria-label="Max validation retries"
          @input="updateRetries"
        />
        <span class="text-xs text-muted-foreground">5</span>
      </div>
    </div>
  </div>
</template>
