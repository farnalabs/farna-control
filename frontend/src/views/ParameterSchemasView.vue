<template>
  <div class="page-wide">
    <template v-if="!editorOpen">
      <PageHeader
        :title="$t('views.ParameterSchemasView.title')"
        :subtitle="$t('views.ParameterSchemasView.subtitle')"
      >
        <template #right>
          <Button data-testid="paramschema-new" @click="startNewSchema">
            {{ $t('views.ParameterSchemasView.new_schema') }}
          </Button>
        </template>
      </PageHeader>

      <TableSkeleton
        v-if="loading"
        :columns="5"
        :aria-label="$t('views.ParameterSchemasView.loading_schemas')"
      />
      <ErrorAlert v-else-if="error" :message="error" :on-retry="loadSchemas" />

      <template v-else>
        <EmptyState
          v-if="schemas.length === 0"
          :title="$t('views.ParameterSchemasView.no_schemas')"
          :description="$t('views.ParameterSchemasView.no_schemas_hint')"
        />

        <div v-else class="table-wrapper">
          <table class="w-full text-left text-sm">
            <thead>
              <tr>
                <th class="table-header">{{ $t('views.ParameterSchemasView.name') }}</th>
                <th class="table-header">{{ $t('views.ParameterSchemasView.description') }}</th>
                <th class="table-header">{{ $t('views.ParameterSchemasView.version') }}</th>
                <th class="table-header">{{ $t('views.ParameterSchemasView.parameters') }}</th>
                <th class="table-header table-cell-numeric">{{ $t('views.ParameterSchemasView.actions') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr
                v-for="schema in schemas"
                :key="schema.id"
                class="hover:bg-muted/30 transition-colors cursor-pointer"
                tabindex="0"
                @click="editSchema(schema)"
                @keydown.enter="editSchema(schema)"
                @keydown.space.prevent="editSchema(schema)"
              >
                <td class="table-cell font-medium">{{ schema.name }}</td>
                <td class="table-cell text-muted-foreground">{{ schema.description || '—' }}</td>
                <td class="table-cell">v{{ schema.version }}</td>
                <td class="table-cell">{{ schema.parameters?.length ?? 0 }}</td>
                <td class="table-cell-numeric">
                  <Button
                    type="button"
                    variant="danger-text"
                    size="xs"
                    :aria-label="$t('views.ParameterSchemasView.delete')"
                    data-testid="paramschema-delete"
                    @click.stop="confirmDelete(schema)"
                  >
                    <template #icon><Trash2 class="h-4 w-4" aria-hidden="true" /></template>
                  </Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div v-if="deleteConfirmId" class="mt-4 rounded-lg border border-destructive/50 bg-destructive/10 p-4">
          <p class="text-sm font-medium text-destructive-text">
            {{ $t('views.ParameterSchemasView.delete_confirm', { name: deleteConfirmName }) }}
          </p>
          <p v-if="deleteRefError" class="mt-1 text-sm text-destructive-text">{{ deleteRefError }}</p>
          <div class="mt-3 flex items-center gap-2">
            <Button :disabled="deleting" variant="danger" data-testid="paramschema-delete-confirm" @click="doDelete">
              {{ deleting ? $t('views.ParameterSchemasView.deleting') : $t('views.ParameterSchemasView.delete') }}
            </Button>
            <Button
              type="button"
              variant="secondary"
              data-testid="paramschema-delete-cancel"
              @click="deleteConfirmId = null"
            >
              {{ $t('views.ParameterSchemasView.cancel') }}
            </Button>
          </div>
        </div>
      </template>
    </template>

    <!-- Schema Editor -->
    <template v-else>
      <div class="mb-4">
        <Button
          type="button"
          variant="secondary-text"
          size="sm"
          class="gap-1"
          data-testid="paramschema-back"
          @click="closeEditor"
        >
          <ChevronLeft class="h-4 w-4" aria-hidden="true" />
          {{ $t('views.ParameterSchemasView.back') }}
        </Button>
      </div>

      <!-- Schema details tabs -->
      <Tabs v-model:value="activeEditorTab" class="w-full">
        <TabList>
          <Tab value="schema">{{ $t('views.ParameterSchemasView.tab_schema') }}</Tab>
          <Tab value="sets">{{ $t('views.ParameterSchemasView.tab_sets') }}</Tab>
          <Tab value="references">{{ $t('views.ParameterSchemasView.tab_references') }}</Tab>
          <Tab value="validate">{{ $t('views.ParameterSchemasView.tab_validate') }}</Tab>
        </TabList>

<TabPanels>

        <!-- Schema Tab -->
        <TabPanel value="schema" class="space-y-6 pt-4">
          <header class="flex items-center justify-between">
            <div>
              <h2 class="text-xl font-semibold">{{ isNew ? $t('views.ParameterSchemasView.new_schema_title') : schemaForm.name || $t('views.ParameterSchemasView.edit_schema_title') }}</h2>
              <p v-if="!isNew" class="text-sm text-muted-foreground">v{{ editingSchema?.version ?? 1 }}</p>
            </div>
            <div class="flex items-center gap-2">
              <Button :disabled="saving || !schemaForm.name.trim()" data-testid="paramschema-save" @click="saveSchema">
                {{ saving ? $t('views.ParameterSchemasView.saving') : (isNew ? $t('views.ParameterSchemasView.create') : $t('views.ParameterSchemasView.save_as_new_version')) }}
              </Button>
              <Button
                type="button"
                variant="secondary"
                data-testid="paramschema-cancel"
                @click="closeEditor"
              >
                {{ $t('views.ParameterSchemasView.cancel') }}
              </Button>
            </div>
          </header>

          <!--
            Save-form failure: the user fixes the form and clicks Save again;
            an automatic Retry could double-create, so none is offered.
          -->
          <ErrorAlert v-if="saveError" :message="saveError" :retryable="false" />
          <Notice v-if="saveSuccess" variant="success" :icon="false" class="text-sm">
            {{ saveSuccess }}
          </Notice>

          <div class="space-y-4">
            <div>
              <Field id="paramschema-name" :label="$t('views.ParameterSchemasView.name')">
                <Input
                  v-model="schemaForm.name"
                  :aria-label="$t('views.ParameterSchemasView.name')"
                  type="text"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                  :placeholder="$t('views.ParameterSchemasView.name_placeholder')"
                  data-testid="paramschema-name-input"
                />
              </Field>
            </div>
            <div>
              <label for="paramschema-description" class="mb-1 block text-sm font-medium">{{ $t('views.ParameterSchemasView.description') }}</label>
              <textarea id="paramschema-description"
                v-model="schemaForm.description"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                rows="2"
                :placeholder="$t('views.ParameterSchemasView.desc_placeholder')"
                data-testid="paramschema-desc-input"
              />
            </div>
          </div>

          <!-- Parameter Editor -->
          <div>
            <div class="flex items-center justify-between mb-3">
              <h3 class="text-sm font-semibold">{{ $t('views.ParameterSchemasView.parameters') }}</h3>
              <Button variant="secondary" size="sm" data-testid="paramschema-add-param" @click="addParameter">
                {{ $t('views.ParameterSchemasView.add_parameter') }}
              </Button>
            </div>

            <div v-if="schemaForm.parameters.length === 0" class="rounded-lg border border-dashed p-6 text-center text-sm text-muted-foreground">
              {{ $t('views.ParameterSchemasView.no_parameters') }}
            </div>

            <div v-else class="space-y-3">
              <div
                v-for="(param, idx) in schemaForm.parameters"
                :key="idx"
                class="rounded-lg border bg-card p-4"
                :data-testid="`paramschema-param-${idx}`"
              >
                <div class="flex items-start justify-between gap-2">
                  <div class="flex-1 space-y-3">
                    <div class="grid grid-cols-2 gap-3">
                      <div>
                      <Field :id="'paramschema-param-name-' + idx" :label="$t('views.ParameterSchemasView.param_name')" label-class="mb-1 block text-xs text-muted-foreground">
                        <Input
                          v-model="param.name"
                          :aria-label="$t('views.ParameterSchemasView.param_name')"
                          type="text"
                          class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm font-mono"
                          :placeholder="$t('views.ParameterSchemasView.param_name_placeholder')"
                          :data-testid="`paramschema-param-name-${idx}`"
                        />
                      </Field>
                      </div>
                      <div>
                      <Field :id="'paramschema-param-label-' + idx" :label="$t('views.ParameterSchemasView.param_label')" label-class="mb-1 block text-xs text-muted-foreground">
                        <Input
                          v-model="param.label"
                          :aria-label="$t('views.ParameterSchemasView.param_label')"
                          type="text"
                          class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                          :placeholder="$t('views.ParameterSchemasView.param_label_placeholder')"
                          :data-testid="`paramschema-param-label-${idx}`"
                        />
                      </Field>
                      </div>
                    </div>
                    <div>
                      <Field :id="'paramschema-param-desc-' + idx" :label="$t('views.ParameterSchemasView.param_desc')" label-class="mb-1 block text-xs text-muted-foreground">
                        <Input
                          v-model="param.description"
                          :aria-label="$t('views.ParameterSchemasView.param_desc')"
                          type="text"
                          class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                          :placeholder="$t('views.ParameterSchemasView.param_desc_placeholder')"
                          :data-testid="`paramschema-param-desc-${idx}`"
                        />
                      </Field>
                    </div>
                    <div class="grid grid-cols-2 gap-3">
                      <div>
                      <label :for="'paramschema-param-type-' + idx" class="mb-1 block text-xs text-muted-foreground">{{ $t('views.ParameterSchemasView.param_type') }}</label>
                      <AppSelect
                        :id="'paramschema-param-type-' + idx"
                        v-model="param.type"
                        :options="parameterTypeOptions"
                        option-label="label"
                        option-value="value"
                        :label="$t('views.ParameterSchemasView.param_type_label')"
                        class="w-full"
                        :data-testid="`paramschema-param-type-${idx}`"
                        @change="onParamTypeChange(param)"
                      />
                      </div>
                      <div class="flex items-end gap-2 pb-1">
                        <Checkbox
                          :model-value="param.required"
                          :label="$t('views.ParameterSchemasView.param_required')"
                          wrapper-class="flex items-center gap-1.5 text-sm cursor-pointer"
                          control-class="h-4 w-4 rounded border-gray-300"
                          :data-testid="`paramschema-param-required-${idx}`"
                          @update:model-value="param.required = $event"
                        />
                        <Checkbox v-if="param.type === 'string'"
                          :model-value="param.multiline"
                          :label="$t('views.ParameterSchemasView.param_multiline')"
                          wrapper-class="flex items-center gap-1.5 text-sm cursor-pointer"
                          control-class="h-4 w-4 rounded border-gray-300"
                          :data-testid="`paramschema-param-multiline-${idx}`"
                          @update:model-value="param.multiline = $event"
                        />
                      </div>
                    </div>
                    <div v-if="param.type === 'number'" class="grid grid-cols-2 gap-3">
                      <div>
                      <Field :id="'paramschema-param-min-' + idx" :label="$t('views.ParameterSchemasView.param_min')" label-class="mb-1 block text-xs text-muted-foreground">
                        <Input
                          v-model.number="param.minimum"
                          :aria-label="$t('views.ParameterSchemasView.param_min')"
                          type="number"
                          class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                          :data-testid="`paramschema-param-min-${idx}`"
                        />
                      </Field>
                      </div>
                      <div>
                      <Field :id="'paramschema-param-max-' + idx" :label="$t('views.ParameterSchemasView.param_max')" label-class="mb-1 block text-xs text-muted-foreground">
                        <Input
                          v-model.number="param.maximum"
                          :aria-label="$t('views.ParameterSchemasView.param_max')"
                          type="number"
                          class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                          :data-testid="`paramschema-param-max-${idx}`"
                        />
                      </Field>
                      </div>
                    </div>
                    <div v-if="param.type === 'select'">
                      <!-- Group heading, not a <label>: it has no single control
                           to associate with (each option input carries its own
                           aria-label), so a `for` here pointed at nothing. -->
                      <span class="mb-1 block text-xs text-muted-foreground">{{ $t('views.ParameterSchemasView.param_options') }}</span>
                      <div class="space-y-1">
                        <div v-for="(_, oi) in (param.options || [])" :key="oi" class="flex items-center gap-1">
                          <Input
                            v-model="(param.options ?? [])[oi]"
                            type="text"
                            :aria-label="$t('views.ParameterSchemasView.param_options')"
                            class="flex-1 rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                            :placeholder="$t('views.ParameterSchemasView.option_placeholder')"
                            :data-testid="`paramschema-param-option-${idx}-${oi}`"
                          />
                          <Button
                            type="button"
                            variant="danger-text"
                            size="xs"
                            :aria-label="$t('views.ParameterSchemasView.remove_option')"
                            data-testid="paramschema-remove-option"
                            @click="(param.options ?? []).splice(oi, 1)"
                          >
                            <template #icon><X class="h-3 w-3" aria-hidden="true" /></template>
                          </Button>
                        </div>
                        <Button
                          type="button"
                          variant="link"
                          size="sm"
                          class="text-xs"
                          data-testid="paramschema-add-option"
                          @click="(param.options = param.options || []).push('')"
                        >
                          {{ $t('views.ParameterSchemasView.add_option') }}
                        </Button>
                      </div>
                    </div>
                    <div>
                      <label :for="'paramschema-param-default-' + idx" class="mb-1 block text-xs text-muted-foreground">{{ $t('views.ParameterSchemasView.param_default') }}</label>
                      <Input
                        :id="'paramschema-param-default-' + idx"
                        v-if="param.type === 'string'"
                        :model-value="textValue(param.default_value)"
                        @update:model-value="(value) => setDefault(param, value)"
                        type="text"
                        class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                        :data-testid="`paramschema-param-default-${idx}`"
                      />
                      <Input
                        :id="'paramschema-param-default-' + idx"
                        v-else-if="param.type === 'number'"
                        :model-value="textValue(param.default_value)"
                        @update:model-value="(value) => setDefault(param, value)"
                        type="number"
                        class="w-full rounded-lg border border-input bg-background px-3 py-1.5 text-sm"
                        :data-testid="`paramschema-param-default-${idx}`"
                      />
                      <AppSelect
                        :id="'paramschema-param-default-' + idx"
                        v-else-if="param.type === 'boolean'"
                        :model-value="param.default_value"
                        @update:model-value="(value) => setDefault(param, value)"
                        :options="booleanOptions"
                        option-label="label"
                        option-value="value"
                        :label="$t('views.ParameterSchemasView.param_default_label')"
                        class="w-full"
                        :data-testid="`paramschema-param-default-${idx}`"
                      />
                      <AppSelect
                        :id="'paramschema-param-default-' + idx"
                        v-else-if="param.type === 'select' && param.options?.length"
                        :model-value="param.default_value"
                        @update:model-value="(value) => setDefault(param, value)"
                        :options="parameterOptionValues(param.options)"
                        option-label="label"
                        option-value="value"
                        :label="$t('views.ParameterSchemasView.param_default_label')"
                        class="w-full"
                        :data-testid="`paramschema-param-default-${idx}`"
                      />
                      <span v-else class="text-sm text-muted-foreground">—</span>
                    </div>
                  </div>
                  <Button
                    type="button"
                    variant="danger-text"
                    size="xs"
                    class="shrink-0"
                    :aria-label="$t('views.ParameterSchemasView.remove_param')"
                    @click="removeParameter(idx)"
                    data-testid="paramschema-remove-param"
                  >
                    <template #icon><X class="h-4 w-4" aria-hidden="true" /></template>
                  </Button>
                </div>
              </div>
            </div>
          </div>
        </TabPanel>

        <!-- Parameter Sets Tab -->
        <TabPanel value="sets" class="space-y-4 pt-4">
          <section class="space-y-4">
            <CardHeader heading-level="h2" header-class="mb-0!" :title="$t('views.ParameterSchemasView.parameter_sets')">
              <template #actions>
                <Button size="sm" @click="startNewSet" data-testid="paramschema-new-set">
                  {{ $t('views.ParameterSchemasView.new_set') }}
                </Button>
              </template>
            </CardHeader>

            <div v-if="setsLoading">
              <output class="sr-only" aria-live="polite">{{ $t('views.ParameterSchemasView.loading_sets') }}</output>
              <div class="space-y-2" aria-busy="true">
                <div
                  v-for="n in 4"
                  :key="`paramschema-sets-skeleton-${n}`"
                  class="flex items-center justify-between rounded-lg border bg-card px-4 py-3"
                >
                  <div class="space-y-2">
                    <SkeletonBlock height-class="h-4 w-40" />
                    <SkeletonBlock height-class="h-3 w-56" />
                  </div>
                  <SkeletonBlock height-class="h-6 w-24" />
                </div>
              </div>
            </div>
            <ErrorAlert v-else-if="setsError" :message="setsError" :on-retry="loadSets" />

            <div v-else-if="sets.length === 0" class="rounded-lg border border-dashed p-6 text-center text-sm text-muted-foreground">
              {{ $t('views.ParameterSchemasView.no_sets') }}
            </div>

            <div v-else class="space-y-2">
              <div
                v-for="set in sets"
                :key="set.id"
                class="flex items-center justify-between rounded-lg border bg-card px-4 py-3"
                :data-testid="`paramschema-set-${set.id}`"
              >
                <div>
                  <p class="text-sm font-medium">{{ set.name }}</p>
                  <p class="text-xs text-muted-foreground">{{ set.description || '—' }}</p>
                </div>
                <div class="flex items-center gap-1">
                  <Button
                    type="button"
                    variant="secondary-text"
                    size="sm"
                    class="text-xs"
                    @click="editSet(set)"
                    data-testid="paramschema-edit-set"
                  >
                    {{ $t('views.ParameterSchemasView.edit') }}
                  </Button>
                  <button
                    type="button"
                    class="rounded px-2 py-1 text-xs text-muted-foreground hover:text-destructive"
                    @click="cloneSet(set)"
                    data-testid="paramschema-clone-set"
                  >
                    {{ $t('views.ParameterSchemasView.clone') }}
                  </button>
                  <Button
                    type="button"
                    variant="danger-text"
                    size="xs"
                    :aria-label="$t('views.ParameterSchemasView.delete')"
                    data-testid="paramschema-delete-set"
                    @click="confirmDeleteSet(set)"
                  >
                    <template #icon><Trash2 class="h-3 w-3" aria-hidden="true" /></template>
                  </Button>
                </div>
              </div>
            </div>
          </section>

          <!-- Set Editor -->
          <BaseCard v-if="editingSet" padding="md" class="space-y-4">
            <h4 class="text-sm font-semibold">{{ editingSetId ? $t('views.ParameterSchemasView.edit_set') : $t('views.ParameterSchemasView.new_set') }}</h4>

            <div class="space-y-3">
              <div>
              <Field id="paramschema-set-name" :label="$t('views.ParameterSchemasView.name')">
                <Input
                  v-model="setForm.name"
                  :aria-label="$t('views.ParameterSchemasView.name')"
                  type="text"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                  :placeholder="$t('views.ParameterSchemasView.set_name_placeholder')"
                  data-testid="paramschema-set-name"
                />
              </Field>
              </div>
              <div>
              <Field id="paramschema-set-desc" :label="$t('views.ParameterSchemasView.description')">
                <Input
                  v-model="setForm.description"
                  :aria-label="$t('views.ParameterSchemasView.description')"
                  type="text"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                  :placeholder="$t('views.ParameterSchemasView.desc_placeholder')"
                  data-testid="paramschema-set-desc"
                />
              </Field>
              </div>
            </div>

            <div class="space-y-3">
              <h5 class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{{ $t('views.ParameterSchemasView.parameter_values') }}</h5>
              <div
                v-for="param in schemaForm.parameters"
                :key="param.name"
                class="space-y-1"
              >
              <label :for="'paramschema-set-value-' + param.name" class="block text-xs font-medium text-muted-foreground">
                {{ param.label || param.name }}
                <span v-if="param.required" class="text-destructive">*</span>
              </label>

              <textarea
                v-if="param.type === 'string' && param.multiline"
                :id="'paramschema-set-value-' + param.name"
                :value="textValue(setForm.values[param.name])"
                @input="onTextInput(setForm.values, param.name, $event)"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                rows="3"
                :placeholder="param.placeholder || ''"
                :data-testid="`paramschema-set-value-${param.name}`"
              />
              <Input
                v-else-if="param.type === 'string'"
                :id="'paramschema-set-value-' + param.name"
                :model-value="textValue(setForm.values[param.name])"
                @update:model-value="(value) => setValue(setForm.values, param.name, value)"
                type="text"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                :placeholder="param.placeholder || ''"
                :data-testid="`paramschema-set-value-${param.name}`"
              />
                <Input
                  v-else-if="param.type === 'number'"
                  :id="'paramschema-set-value-' + param.name"
                  :model-value="textValue(setForm.values[param.name])"
                  @update:model-value="(value) => setValue(setForm.values, param.name, value)"
                  type="number"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                  :min="param.minimum"
                  :max="param.maximum"
                  :data-testid="`paramschema-set-value-${param.name}`"
                />
                 <AppSelect
                   v-else-if="param.type === 'boolean'"
                   :id="'paramschema-set-value-' + param.name"
                   :model-value="setForm.values[param.name]"
                   @update:model-value="(value) => setValue(setForm.values, param.name, value)"
                   :options="booleanOptions"
                   option-label="label"
                   option-value="value"
                   :label="$t('views.ParameterSchemasView.parameter_values_label')"
                   class="w-full"
                   :data-testid="`paramschema-set-value-${param.name}`"
                 />
                 <AppSelect
                   v-else-if="param.type === 'select'"
                   :id="'paramschema-set-value-' + param.name"
                   :model-value="setForm.values[param.name]"
                   @update:model-value="(value) => setValue(setForm.values, param.name, value)"
                   :options="parameterOptionValues(param.options || [])"
                   option-label="label"
                   option-value="value"
                   :label="$t('views.ParameterSchemasView.parameter_values_label')"
                   class="w-full"
                   :data-testid="`paramschema-set-value-${param.name}`"
                 />
                <div v-else-if="param.type === 'model_backend_ref'">
                   <AppSelect
                     :id="'paramschema-set-value-' + param.name"
                     :model-value="setForm.values[param.name]"
                     @update:model-value="(value) => setValue(setForm.values, param.name, value)"
                     :options="modelBackendOptions"
                     option-label="label"
                     option-value="value"
                      :label="$t('views.ParameterSchemasView.model_backend_select_label')"

                     class="w-full"
                     :data-testid="`paramschema-set-value-${param.name}`"
                   />
                </div>
                <div v-else-if="param.type === 'schema_ref'">
                   <AppSelect
                     :id="'paramschema-set-value-' + param.name"
                     :model-value="setForm.values[param.name]"
                     @update:model-value="(value) => setValue(setForm.values, param.name, value)"
                     :options="schemaOptions"
                     option-label="label"
                     option-value="value"
                      :label="$t('views.ParameterSchemasView.schema_select_label')"

                     class="w-full"
                     :data-testid="`paramschema-set-value-${param.name}`"
                   />
                </div>
              </div>
            </div>

            <div v-if="setSaveError" class="text-sm text-destructive">{{ setSaveError }}</div>
            <div class="flex items-center gap-2">
              <Button :disabled="setSaving || !setForm.name.trim()" @click="saveSet" data-testid="paramschema-set-save">
                {{ setSaving ? $t('views.ParameterSchemasView.saving') : $t('views.ParameterSchemasView.save') }}
              </Button>
              <Button type="button"
                variant="secondary"
                data-testid="paramschema-set-cancel"
                @click="cancelSetEdit"
              >
                {{ $t('views.ParameterSchemasView.cancel') }}
              </Button>
            </div>
          </BaseCard>

          <div v-if="deleteSetConfirmId" class="rounded-lg border border-destructive/50 bg-destructive/10 p-4">
            <p class="text-sm font-medium text-destructive-text">
              {{ $t('views.ParameterSchemasView.delete_set_confirm', { name: deleteSetConfirmName }) }}
            </p>
            <p v-if="deleteSetError" class="mt-1 text-sm text-destructive-text">{{ deleteSetError }}</p>
            <div class="mt-3 flex items-center gap-2">
              <Button :disabled="deletingSet" variant="danger" data-testid="paramschema-delete-set-confirm" @click="doDeleteSet">
                {{ deletingSet ? $t('views.ParameterSchemasView.deleting') : $t('views.ParameterSchemasView.delete') }}
              </Button>
              <Button type="button"
                variant="secondary"
                data-testid="paramschema-delete-set-cancel"
                @click="deleteSetConfirmId = null"
              >
                {{ $t('views.ParameterSchemasView.cancel') }}
              </Button>
            </div>
          </div>
        </TabPanel>

        <!-- References Tab -->
        <TabPanel value="references" class="space-y-4 pt-4">
          <div v-if="refsLoading">
            <output class="sr-only" aria-live="polite">{{ $t('views.ParameterSchemasView.loading_references') }}</output>
            <div class="space-y-4" aria-busy="true">
              <div class="space-y-2">
                <SkeletonBlock height-class="h-4 w-56" />
                <SkeletonBlock height-class="h-4 w-64" />
                <SkeletonBlock height-class="h-4 w-48" />
              </div>
              <div class="space-y-2 pt-2">
                <SkeletonBlock height-class="h-4 w-56" />
                <SkeletonBlock height-class="h-4 w-64" />
              </div>
            </div>
          </div>
          <ErrorAlert v-else-if="refsError" :message="refsError" :on-retry="loadReferences" />

          <template v-else>
            <div v-if="!references" class="text-sm text-muted-foreground">
              {{ $t('views.ParameterSchemasView.select_schema_for_refs') }}
            </div>

            <div v-else>
              <h4 class="mb-2 text-sm font-semibold">{{ $t('views.ParameterSchemasView.agents_using') }} ({{ references.agents?.length || 0 }})</h4>
              <div v-if="!references.agents?.length" class="text-sm text-muted-foreground">—</div>
              <ul v-else class="space-y-1">
                <li v-for="agent in references.agents" :key="agent.id" class="text-sm">
                  <!-- No agent-detail route exists: /admin/agents/:id is not
                       registered, so the catch-all redirect silently sent the
                       operator to the dashboard. Show the reference as text
                       rather than promising navigation that cannot happen. -->
                  <span :data-testid="`paramschema-ref-agent-${agent.id}`">
                    {{ agent.name || shortId(agent.id) }}
                  </span>
                </li>
              </ul>

              <h4 class="mt-4 mb-2 text-sm font-semibold">{{ $t('views.ParameterSchemasView.sets_using') }} ({{ references.sets?.length || 0 }})</h4>
              <div v-if="!references.sets?.length" class="text-sm text-muted-foreground">—</div>
              <ul v-else class="space-y-1">
                <li v-for="set in references.sets" :key="set.id" class="text-sm text-muted-foreground">
                  {{ set.name || shortId(set.id) }}
                </li>
              </ul>
            </div>
          </template>
        </TabPanel>

        <!-- Validate Tab -->
        <TabPanel value="validate" class="space-y-4 pt-4">
          <p class="text-sm text-muted-foreground">{{ $t('views.ParameterSchemasView.validate_desc') }}</p>

          <div class="space-y-2">
            <div
              v-for="param in schemaForm.parameters"
              :key="param.name"
              class="space-y-1"
            >
              <label :for="'paramschema-validate-value-' + param.name" class="block text-xs font-medium text-muted-foreground">{{ param.label || param.name }}</label>

              <textarea
                v-if="param.type === 'string' && param.multiline"
                :id="'paramschema-validate-value-' + param.name"
                :value="textValue(validateValues[param.name])"
                @input="onTextInput(validateValues, param.name, $event)"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                rows="2"
                :data-testid="`paramschema-validate-value-${param.name}`"
              />
              <Input
                v-else-if="param.type === 'string'"
                :id="'paramschema-validate-value-' + param.name"
                :model-value="textValue(validateValues[param.name])"
                @update:model-value="(value) => setValue(validateValues, param.name, value)"
                type="text"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                :data-testid="`paramschema-validate-value-${param.name}`"
              />
              <Input
                v-else-if="param.type === 'number'"
                :id="'paramschema-validate-value-' + param.name"
                :model-value="textValue(validateValues[param.name])"
                @update:model-value="(value) => setValue(validateValues, param.name, value)"
                type="number"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                :data-testid="`paramschema-validate-value-${param.name}`"
              />
               <AppSelect
                 v-else-if="param.type === 'boolean'"
                 :id="'paramschema-validate-value-' + param.name"
                 :model-value="validateValues[param.name]"
                 @update:model-value="(value) => setValue(validateValues, param.name, value)"
                 :options="booleanOptions"
                 option-label="label"
                 option-value="value"
                 :label="$t('views.ParameterSchemasView.parameter_values_label')"
                 class="w-full"
                 :data-testid="`paramschema-validate-value-${param.name}`"
               />
               <AppSelect
                 v-else-if="param.type === 'select'"
                 :id="'paramschema-validate-value-' + param.name"
                 :model-value="validateValues[param.name]"
                 @update:model-value="(value) => setValue(validateValues, param.name, value)"
                 :options="parameterOptionValues(param.options || [])"
                 option-label="label"
                 option-value="value"
                 :label="$t('views.ParameterSchemasView.parameter_values_label')"
                 class="w-full"
                 :data-testid="`paramschema-validate-value-${param.name}`"
               />
            </div>
          </div>

          <div class="flex items-center gap-2">
            <Button :disabled="validating" data-testid="paramschema-validate" @click="doValidate">
              {{ validating ? $t('views.ParameterSchemasView.validating') : $t('views.ParameterSchemasView.validate') }}
            </Button>
          </div>

          <div v-if="validateResult !== null" class="space-y-2">
            <Notice v-if="validateResult.valid" variant="success" :icon="false" padding="sm" class="text-sm">
              {{ $t('views.ParameterSchemasView.validation_passed') }}
            </Notice>
            <ErrorAlert v-else compact>
              <p class="text-sm font-medium text-destructive-text">{{ $t('views.ParameterSchemasView.validation_failed') }}</p>
              <ul v-if="validateResult.errors?.length" class="mt-1 list-inside list-disc text-sm text-destructive-text">
                <li v-for="(e, i) in validateResult.errors" :key="i">{{ e.field || e.message || e }}</li>
              </ul>
            </ErrorAlert>
          </div>
        </TabPanel>
      </TabPanels>
</Tabs>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/schema'
import { useDataFetch } from '../composables/useDataFetch'
import { booleanOptions, parameterOptionValues, parameterTypeOptions } from '../composables/parameterSchemaOptions'
import { formatApiError } from '../lib/api/formatError'
import { shortId } from '../utils/format'
import SkeletonBlock from '../components/shared/SkeletonBlock.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import CardHeader from '../components/ui/CardHeader.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import Button from '../components/ui/Button.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Tabs from 'primevue/tabs'
import TabList from 'primevue/tablist'
import Tab from 'primevue/tab'
import TabPanels from 'primevue/tabpanels'
import TabPanel from 'primevue/tabpanel'
import { Trash2, ChevronLeft, X } from '@lucide/vue'

/**
 * The runtime kinds a parameter default, set value or validation value can
 * hold. One storage slot serves every parameter type, so a value is a union;
 * each control is bound through an accessor below that narrows to the kind its
 * `param.type` branch proves.
 */
type ParameterValue = string | number | boolean | null

/** A value map keyed by parameter name; `undefined` is an unset entry. */
type ParameterValueMap = Record<string, ParameterValue | undefined>

/** The `typeof` names an editor slot may hold (`null` is checked separately). */
const STORABLE_VALUE_TYPES = new Set(['string', 'number', 'boolean'])

/** True when `value` is one of the kinds an editor slot stores. */
function isStorableValue(value: unknown): value is ParameterValue | undefined {
  return value === undefined || value === null || STORABLE_VALUE_TYPES.has(typeof value)
}

/**
 * The value a text or number control displays for a stored value. A boolean
 * never fits a text control, so it reads back as empty.
 */
function textValue(value: ParameterValue | undefined): string | number | null {
  return typeof value === 'string' || typeof value === 'number' ? value : null
}

/** Store a control's emitted value for `name`, narrowed to a storable kind. */
function setValue(values: ParameterValueMap, name: string, value: unknown): void {
  if (isStorableValue(value)) values[name] = value
}

/** Store a parameter's edited default value, narrowed the same way. */
function setDefault(param: ParameterDef, value: unknown): void {
  if (isStorableValue(value)) param.default_value = value
}

/** Commit a native text control's input event into `values`. */
function onTextInput(values: ParameterValueMap, name: string, event: Event): void {
  const target = event.target
  if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
    setValue(values, name, target.value)
  }
}

/** Narrow a wire value map (free-form JSON) to the kinds this editor binds. */
function narrowValueMap(raw: Record<string, unknown> | null | undefined): ParameterValueMap {
  const narrowed: ParameterValueMap = {}
  for (const [key, value] of Object.entries(raw ?? {})) {
    if (isStorableValue(value)) narrowed[key] = value
  }
  return narrowed
}

interface ParameterDef {
  name: string
  label?: string
  description?: string
  type: string
  required: boolean
  default_value?: ParameterValue
  multiline: boolean
  options?: string[]
  minimum?: number
  maximum?: number
  placeholder?: string
}

interface SchemaItem {
  id: string
  organisation_id: string
  name: string
  description: string | null
  version: number
  parameters: ParameterDef[]
  created_at: string
  updated_at: string
  account_id?: string
}

interface SchemaListResponse {
  items: SchemaItem[]
  total: number
  page: number
  page_size: number
}

type SetItem = components['schemas']['SetResponse']

interface ReferenceResponse {
  agents: Array<{ id: string; name?: string }>
  sets: Array<{ id: string; name?: string }>
}

interface ModelBackendItem {
  id: string
  name: string
}

const { t } = useI18n()

const { loading, error, data: schemasResp, load: loadSchemas } = useDataFetch<SchemaListResponse>(
  () => api.GET('/api/v1/parameter-schemas', {
    params: { query: { page: 1, page_size: 100 } },
  }).then(r => ({ data: r.data as unknown as SchemaListResponse, error: r.error })),
  { initialValue: { items: [], total: 0, page: 1, page_size: 100 } },
)

const schemas = computed(() => schemasResp.value?.items ?? [])

const editingSchema = ref<SchemaItem | null>(null)
// "New Schema" opens the editor with no schema loaded — creatingSchema keeps
// the editor branch visible while editingSchema is still null (FAR-608).
const creatingSchema = ref(false)
const editorOpen = computed(() => editingSchema.value !== null || creatingSchema.value)
const isNew = computed(() => !editingSchema.value?.id)
const saving = ref(false)
const saveError = ref<string | null>(null)
const saveSuccess = ref<string | null>(null)
const activeEditorTab = ref('schema')

const schemaForm = ref<{ name: string; description?: string; parameters: ParameterDef[] }>({
  name: '',
  description: '',
  parameters: [],
})

function createEmptyParam(): ParameterDef {
  return { name: '', label: '', description: '', type: 'string', required: false, default_value: undefined, multiline: false, options: [], minimum: undefined, maximum: undefined }
}

function onParamTypeChange(param: ParameterDef) {
  if (param.type !== 'select') param.options = undefined
  if (param.type !== 'number') { param.minimum = undefined; param.maximum = undefined }
  if (param.type !== 'string') param.multiline = false
}

function addParameter() {
  schemaForm.value.parameters.push(createEmptyParam())
}

function removeParameter(idx: number) {
  schemaForm.value.parameters.splice(idx, 1)
}

function startNewSchema() {
  creatingSchema.value = true
  editingSchema.value = null
  schemaForm.value = { name: '', description: '', parameters: [] }
  saveError.value = null
  saveSuccess.value = null
  activeEditorTab.value = 'schema'
}

function editSchema(schema: SchemaItem) {
  creatingSchema.value = false
  editingSchema.value = schema
  schemaForm.value = {
    name: schema.name,
    description: schema.description || '',
    parameters: (schema.parameters || []).map((p) => ({
      ...p,
      required: p.required ?? false,
      multiline: p.multiline ?? false,
    })),
  }
  saveError.value = null
  saveSuccess.value = null
  activeEditorTab.value = 'schema'
}

function closeEditor() {
  editingSchema.value = null
  creatingSchema.value = false
  saveError.value = null
  saveSuccess.value = null
  cancelSetEdit()
}

async function saveSchema() {
  saving.value = true
  saveError.value = null
  saveSuccess.value = null

  try {
    const payload = {
      name: schemaForm.value.name,
      description: schemaForm.value.description || null,
      parameters: schemaForm.value.parameters.map((p) => ({
        ...p,
        description: p.description || null,
        label: p.label || null,
        default_value: p.default_value ?? null,
        placeholder: p.placeholder || null,
        options: p.options?.length ? p.options : null,
      })),
    }

    let resp
    if (isNew.value) {
      resp = await api.POST('/api/v1/parameter-schemas', { body: payload })
    } else if (editingSchema.value) {
      resp = await api.PUT('/api/v1/parameter-schemas/{schema_id}', {
        params: { path: { schema_id: editingSchema.value.id } },
        body: { ...payload, version: editingSchema.value.version },
      })
    }

    if (resp?.error) {
      saveError.value = formatApiError(resp.error)
      return
    }
    saveSuccess.value = isNew.value
      ? t('views.ParameterSchemasView.schema_created')
      : t('views.ParameterSchemasView.schema_saved_new_version')
    await loadSchemas()
    if (resp?.data) {
      // Adopt the created/updated schema so the editor switches from the
      // "new schema" state to the normal edit flow.
      creatingSchema.value = false
      editingSchema.value = resp.data as unknown as SchemaItem
    }
  } catch (err: unknown) {
    saveError.value = formatApiError(err)
  } finally {
    saving.value = false
  }
}

// Delete schema
const deleteConfirmId = ref<string | null>(null)
const deleteConfirmName = ref('')
const deleting = ref(false)
const deleteRefError = ref<string | null>(null)

function confirmDelete(schema: SchemaItem) {
  deleteConfirmId.value = schema.id
  deleteConfirmName.value = schema.name
  deleteRefError.value = null
}

async function doDelete() {
  if (!deleteConfirmId.value) return
  deleting.value = true
  deleteRefError.value = null
  try {
    const resp = await api.DELETE('/api/v1/parameter-schemas/{schema_id}', {
      params: { path: { schema_id: deleteConfirmId.value } },
    })
    if (resp.error) {
      const msg = formatApiError(resp.error)
      if (resp.response?.status === 409) {
        deleteRefError.value = t('views.ParameterSchemasView.delete_referenced_error')
      } else {
        deleteRefError.value = msg
      }
      return
    }
    deleteConfirmId.value = null
    await loadSchemas()
  } catch (err: unknown) {
    deleteRefError.value = formatApiError(err)
  } finally {
    deleting.value = false
  }
}

// Parameter Sets
const setsLoading = ref(false)
const setsError = ref<string | null>(null)
const sets = ref<SetItem[]>([])

const editingSet = ref(false)
const editingSetId = ref<string | null>(null)
const setForm = ref<{ name: string; description?: string; values: ParameterValueMap }>({ name: '', description: '', values: {} })
const setSaving = ref(false)
const setSaveError = ref<string | null>(null)

async function loadSets() {
  if (!editingSchema.value?.id) return
  setsLoading.value = true
  setsError.value = null
  try {
    const resp = await api.GET('/api/v1/parameter-schemas/{schema_id}/sets', {
      params: { path: { schema_id: editingSchema.value.id } },
    })
    if (resp.error) {
      setsError.value = formatApiError(resp.error)
      return
    }
    sets.value = (resp.data as SetItem[] | undefined) ?? []
  } catch (err: unknown) {
    setsError.value = formatApiError(err)
  } finally {
    setsLoading.value = false
  }
}

function startNewSet() {
  editingSet.value = true
  editingSetId.value = null
  setForm.value = { name: '', description: '', values: {} }
  setSaveError.value = null
}

function editSet(set: SetItem) {
  editingSet.value = true
  editingSetId.value = set.id
  setForm.value = { name: set.name, description: set.description || '', values: narrowValueMap(set.values) }
  setSaveError.value = null
}

function cloneSet(set: SetItem) {
  editingSet.value = true
  editingSetId.value = null
  setForm.value = { name: t('views.ParameterSchemasView.cloned_set_name', { name: set.name }), description: set.description || '', values: narrowValueMap(set.values) }
  setSaveError.value = null
}

function cancelSetEdit() {
  editingSet.value = false
  editingSetId.value = null
  setSaveError.value = null
}

async function saveSet() {
  if (!editingSchema.value?.id) return
  setSaving.value = true
  setSaveError.value = null
  try {
    const payload = { name: setForm.value.name, description: setForm.value.description || null, values: setForm.value.values }
    let resp
    if (editingSetId.value) {
      resp = await api.PUT('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}', {
        params: { path: { schema_id: editingSchema.value.id, set_id: editingSetId.value } },
        body: { ...payload, version: sets.value.find(s => s.id === editingSetId.value)?.version ?? 1 },
      })
    } else {
      resp = await api.POST('/api/v1/parameter-schemas/{schema_id}/sets', {
        params: { path: { schema_id: editingSchema.value.id } },
        body: payload,
      })
    }
    if (resp?.error) {
      setSaveError.value = formatApiError(resp.error)
      return
    }
    cancelSetEdit()
    await loadSets()
  } catch (err: unknown) {
    setSaveError.value = formatApiError(err)
  } finally {
    setSaving.value = false
  }
}

// Delete set
const deleteSetConfirmId = ref<string | null>(null)
const deleteSetConfirmName = ref('')
const deletingSet = ref(false)
const deleteSetError = ref<string | null>(null)

function confirmDeleteSet(set: SetItem) {
  deleteSetConfirmId.value = set.id
  deleteSetConfirmName.value = set.name
  deleteSetError.value = null
}

async function doDeleteSet() {
  if (!deleteSetConfirmId.value || !editingSchema.value?.id) return
  deletingSet.value = true
  deleteSetError.value = null
  try {
    const resp = await api.DELETE('/api/v1/parameter-schemas/{schema_id}/sets/{set_id}', {
      params: { path: { schema_id: editingSchema.value.id, set_id: deleteSetConfirmId.value } },
    })
    if (resp.error) {
      deleteSetError.value = formatApiError(resp.error)
      return
    }
    deleteSetConfirmId.value = null
    await loadSets()
  } catch (err: unknown) {
    deleteSetError.value = formatApiError(err)
  } finally {
    deletingSet.value = false
  }
}

// References
const refsLoading = ref(false)
const refsError = ref<string | null>(null)
const references = ref<ReferenceResponse | null>(null)

async function loadReferences() {
  if (!editingSchema.value?.id) return
  refsLoading.value = true
  refsError.value = null
  try {
    const resp = await api.GET('/api/v1/parameter-schemas/{schema_id}/references', {
      params: { path: { schema_id: editingSchema.value.id } },
    })
    if (resp.error) {
      refsError.value = formatApiError(resp.error)
      return
    }
    references.value = resp.data as unknown as ReferenceResponse
  } catch (err: unknown) {
    refsError.value = formatApiError(err)
  } finally {
    refsLoading.value = false
  }
}

watch(activeEditorTab, (tab) => {
  if (tab === 'sets') void loadSets()
  if (tab === 'references') void loadReferences()
})

// Validate
interface ValidationError { field?: string; message?: string }
const validateValues = ref<ParameterValueMap>({})
const validating = ref(false)
const validateResult = ref<{ valid: boolean; errors?: ValidationError[] } | null>(null)

async function doValidate() {
  if (!editingSchema.value?.id) return
  validating.value = true
  validateResult.value = null
  try {
    const resp = await api.POST('/api/v1/parameter-schemas/{schema_id}/validate', {
      params: { path: { schema_id: editingSchema.value.id } },
      body: { values: validateValues.value },
    })
    if (resp.error) {
      const errDetail: unknown = resp.error.detail
      if (Array.isArray(errDetail)) {
        validateResult.value = { valid: false, errors: errDetail }
      } else {
        validateResult.value = { valid: false, errors: [{ message: formatApiError(resp.error) }] }
      }
      return
    }
    // A 2xx body can still be a failed validation — honour data.valid.
    const result = resp.data as { valid?: boolean; errors?: unknown[] } | undefined
    if (result?.valid === false) {
      validateResult.value = { valid: false, errors: (result.errors ?? []) as ValidationError[] }
    } else {
      validateResult.value = { valid: true }
    }
  } catch (err: unknown) {
    validateResult.value = { valid: false, errors: [{ message: formatApiError(err) }] }
  } finally {
    validating.value = false
  }
}

// Model backends and schemas for ref pickers
const modelBackends = ref<ModelBackendItem[]>([])
const allSchemas = ref<{ id: string; name?: string }[]>([])
const modelBackendOptions = computed(() => [
  { value: undefined, label: '' },
  ...modelBackends.value.map((backend) => ({ value: backend.id, label: backend.name || shortId(backend.id) })),
])
const schemaOptions = computed(() => [
  { value: undefined, label: '' },
  ...allSchemas.value.map((schema) => ({ value: schema.id, label: schema.name || shortId(schema.id) })),
])

async function loadPickers() {
  try {
    const [mbResp, schResp] = await Promise.all([
      api.GET('/api/v1/model-backends', { params: { query: { page: 1, page_size: 100 } } }),
      api.GET('/api/v1/schemas', { params: { query: { page: 1, page_size: 100 } } }),
    ])
    if (mbResp.data) modelBackends.value = (mbResp.data as { items?: ModelBackendItem[] }).items ?? []
    if (schResp.data) allSchemas.value = (schResp.data as { items?: { id: string; name?: string }[] }).items ?? []
  } catch (e: unknown) {
    console.warn('Failed to load picker data', e)
  }
}
void loadPickers()
</script>
