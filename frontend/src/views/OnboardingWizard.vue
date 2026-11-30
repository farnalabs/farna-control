<template>
  <div class="page-narrow">
    <PageHeader
      :title="$t('views.OnboardingWizard.sdlc_onboarding')"
      :subtitle="firstRunActive
        ? $t('views.OnboardingWizard.first_run_page_subtitle')
        : $t('views.OnboardingWizard.guided_setup_wizard_mdash_connect_tools_infer_schemas_browse')"
    />

    <template v-if="!firstRunActive">
    <div class="flex items-center justify-center gap-0">
      <template v-for="(_, i) in steps" :key="i">
        <div class="flex items-center">
          <div
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-xs font-medium transition-colors"
            :class="stepCircleClass(i)"
            :aria-current="i === currentStep ? 'step' : undefined"
          >
            <Check v-if="i < currentStep" class="h-4 w-4" aria-hidden="true" />
            <span v-else>{{ i + 1 }}</span>
          </div>
          <div v-if="i < steps.length - 1" class="mx-2 h-px w-8 sm:w-16" :class="i < currentStep ? 'bg-primary' : 'bg-border'" />
        </div>
      </template>
    </div>

    <BaseCard padding="lg" elevation="sm">
      <header class="mb-6">
        <h2 class="text-xl font-semibold">{{ steps[currentStep].title }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ steps[currentStep].subtitle }}</p>
      </header>

      <!-- Step 0: Welcome -->
      <div v-if="currentStep === 0" class="space-y-4 text-center">
        <div class="mx-auto flex h-16 w-16 items-center justify-center rounded-full bg-primary/10">
          <Layers class="h-8 w-8 text-primary-text" aria-hidden="true" />
        </div>
        <p class="text-muted-foreground">
          {{ $t('views.OnboardingWizard.wizard_guide_before') }} <strong>{{ $t('views.OnboardingWizard.wizard_guide_steps') }}</strong> {{ $t('views.OnboardingWizard.wizard_guide_after') }}
        </p>
        <ul class="mx-auto max-w-md space-y-2 text-left text-sm text-muted-foreground">
          <li v-for="(s, i) in steps.slice(1)" :key="i" class="flex items-start gap-2">
            <span class="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-primary/10 text-xs font-medium text-primary-text">{{ i + 1 }}</span>
            <span><strong>{{ s.title }}:</strong> {{ s.subtitle }}</span>
          </li>
        </ul>
        <div class="mx-auto max-w-md space-y-2 pt-2">
          <Button class="w-full" data-testid="onboarding-wizard-start-first-run" @click="enterFirstRun">
            {{ $t('views.OnboardingWizard.first_run_cta') }}
          </Button>
          <p class="text-xs text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_cta_hint') }}</p>
        </div>
      </div>

      <!-- Step 1: Connect Tools -->
      <div v-if="currentStep === 1" class="space-y-4">
        <div v-if="loadingConnectors" class="space-y-3 py-4" aria-hidden="true">
          <SkeletonBlock height-class="h-16 w-full" />
          <SkeletonBlock height-class="h-16 w-full" />
          <SkeletonBlock height-class="h-16 w-full" />
        </div>
        <ErrorAlert v-else-if="connectorsError" :message="connectorsError" :on-retry="loadConnectors" />
        <EmptyState v-else-if="connectors.length === 0" variant="bare" :title="$t('views.OnboardingWizard.no_connectors_found')">
          <p class="text-sm text-muted-foreground">
            <a href="/settings/connectors" data-testid="onboarding-wizard-create-connector" class="text-primary-text underline">{{ $t('views.OnboardingWizard.create_one') }}</a>
            {{ $t('views.OnboardingWizard.first_then_come_back') }}
          </p>
        </EmptyState>
        <div v-else class="space-y-2">
          <span class="mb-1 block text-sm font-medium">{{ $t('views.OnboardingWizard.select_connector_instance') }}</span>
          <button type="button"
            v-for="c in connectors"
            :key="c.id"
            data-testid="onboarding-wizard-connector-card"
            class="flex w-full items-center gap-3 rounded-lg border p-4 text-left transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            :class="wizardState.connectorId === c.id ? 'border-primary bg-primary/5' : 'border-input'"
            @click="wizardState.connectorId = c.id; wizardState.connectorName = c.name"
          >
            <div class="flex h-5 w-5 shrink-0 items-center justify-center rounded-full border-2" :class="wizardState.connectorId === c.id ? 'border-primary' : 'border-input'">
              <div v-if="wizardState.connectorId === c.id" class="h-2.5 w-2.5 rounded-full bg-primary" />
            </div>
            <div>
              <p class="text-sm font-medium">{{ c.name }}</p>
              <p class="text-xs text-muted-foreground">{{ c.connector_type_id }}</p>
            </div>
          </button>
        </div>
      </div>

      <!-- Step 2: Run Inference -->
      <div v-if="currentStep === 2" class="space-y-4">
        <div class="rounded-lg bg-muted p-3 text-sm text-muted-foreground">
          {{ $t('views.OnboardingWizard.connector_label') }} <strong>{{ wizardState.connectorName }}</strong>
        </div>
        <div>
          <Field id="onboardingwizard-field-7" :label="$t('views.OnboardingWizard.resource_type')">
            <Input
              v-model="wizardState.resourceType"
              type="text"
              :aria-label="$t('views.OnboardingWizard.resource_type')"
              data-testid="onboarding-wizard-resource-type"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.OnboardingWizard.resource_type_placeholder')"
            />
          </Field>
        </div>
        <div>
          <label for="onboardingwizard-field-6" class="mb-1 block text-sm font-medium">{{ $t('views.OnboardingWizard.sample_query') }} <span class="text-muted-foreground">{{ $t('views.OnboardingWizard.optional') }}</span></label>
          <textarea id="onboardingwizard-field-6"
            v-model="wizardState.sampleQuery"
            rows="2"
            data-testid="onboarding-wizard-sample-query"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            :placeholder="$t('views.OnboardingWizard.sample_query_placeholder')"
          />
        </div>
        <div class="flex items-center gap-2">
          <Button :disabled="!wizardState.resourceType.trim() || inferring" data-testid="onboarding-wizard-infer-schema" @click="inferSchema">
            {{ inferring ? $t('views.SchemaInferenceView.inferring') : $t('views.SchemaInferenceView.infer_schema') }}
          </Button>
        </div>
        <ErrorAlert v-if="inferError" :message="inferError" :on-retry="inferSchema" />

        <div v-if="wizardState.draftSchema" class="rounded-lg border bg-card p-4">
          <h3 class="mb-3 text-sm font-semibold">{{ $t('views.OnboardingWizard.draft_label') }}: {{ wizardState.draftSchema.name }}</h3>
          <p v-if="wizardState.draftSchema.description" class="mb-3 text-xs text-muted-foreground">{{ wizardState.draftSchema.description }}</p>
          <div v-if="wizardState.draftSchema.fields.length > 0" class="table-wrapper">
            <table class="w-full text-sm">
              <thead>
                <tr class="border-b text-left text-muted-foreground">
                  <th class="pb-2 font-medium">{{ $t('views.SchemaInferenceView.field_name') }}</th>
                  <th class="pb-2 font-medium">{{ $t('views.SchemaInferenceView.field_type') }}</th>
                  <th class="pb-2 font-medium">{{ $t('views.SchemaInferenceView.field_required') }}</th>
                  <th class="pb-2 font-medium">{{ $t('views.SchemaInferenceView.field_description') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="field in wizardState.draftSchema.fields" :key="field.name" class="border-b last:border-0">
                  <td class="py-2 font-mono text-xs">{{ field.name }}</td>
                  <td class="py-2 font-mono text-xs text-muted-foreground">{{ field.type }}</td>
                  <td class="py-2">
                    <span class="inline-block rounded px-1.5 py-0.5 text-xs font-medium" :class="field.required ? 'bg-primary/10 text-primary-text' : 'bg-muted text-muted-foreground'">
                      {{ field.required ? $t('views.SchemaInferenceView.yes') : $t('views.SchemaInferenceView.no') }}
                    </span>
                  </td>
                  <td class="py-2 text-xs text-muted-foreground">{{ field.description ?? '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="text-sm text-muted-foreground">{{ $t('views.SchemaInferenceView.no_fields_inferred') }}</p>
        </div>
      </div>

      <!-- Step 3: Review Schemas -->
      <div v-if="currentStep === 3" class="space-y-4">
        <EmptyState v-if="!wizardState.draftSchema" variant="bare" :title="$t('views.OnboardingWizard.no_schema_inferred')" />
        <template v-else>
          <div class="flex items-center gap-4">
            <div>
              <Field id="onboardingwizard-field-5" :label="$t('views.OnboardingWizard.schema_name')">
                <Input
                  v-model="editableSchemaName"
                  type="text"
                  :aria-label="$t('views.OnboardingWizard.schema_name')"
                  data-testid="onboarding-wizard-schema-name"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
              </Field>
            </div>
            <div class="flex-1">
              <Field id="onboardingwizard-field-4" :label="$t('views.OnboardingWizard.description')">
                <Input
                  v-model="editableSchemaDescription"
                  type="text"
                  :aria-label="$t('views.OnboardingWizard.description')"
                  data-testid="onboarding-wizard-schema-description"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
              </Field>
            </div>
          </div>
          <div>
            <h3 class="mb-2 text-sm font-medium">{{ $t('views.OnboardingWizard.fields') }} <span class="text-muted-foreground">{{ $t('views.OnboardingWizard.fields_hint') }}</span></h3>
            <div class="table-wrapper">
              <table class="w-full text-sm">
                <thead>
                  <tr class="border-b text-left text-muted-foreground">
                    <th class="pb-2 font-medium">{{ $t('views.OnboardingWizard.name') }}</th>
                    <th class="pb-2 font-medium">{{ $t('views.OnboardingWizard.type') }}</th>
                    <th class="pb-2 font-medium">{{ $t('views.OnboardingWizard.required') }}</th>
                    <th class="pb-2 font-medium">{{ $t('views.OnboardingWizard.description') }}</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="field in wizardState.draftSchema.fields" :key="field.name" class="border-b last:border-0">
                    <td class="py-2 font-mono text-xs">{{ field.name }}</td>
                    <td class="py-2 font-mono text-xs text-muted-foreground">{{ field.type }}</td>
                    <td class="py-2">
                      <span class="inline-block rounded px-1.5 py-0.5 text-xs font-medium" :class="field.required ? 'bg-primary/10 text-primary-text' : 'bg-muted text-muted-foreground'">{{ field.required ? $t('views.SchemaInferenceView.yes') : $t('views.SchemaInferenceView.no') }}</span>
                    </td>
                    <td class="py-2 text-xs text-muted-foreground">{{ field.description ?? '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
          <div class="flex items-center gap-2">
          <Button :disabled="savingSchema" data-testid="onboarding-wizard-confirm-save-schema" @click="saveSchema">
            {{ savingSchema ? $t('views.OnboardingWizard.saving') : $t('views.OnboardingWizard.confirm_save_schema') }}
          </Button>
          </div>
          <div v-if="schemaSaveError" class="text-sm text-destructive">{{ schemaSaveError }}</div>
          <div v-if="wizardState.publishedSchemaId" class="rounded-lg bg-success/10 p-3 text-sm text-success-text">
            {{ $t('views.OnboardingWizard.schema_saved', { name: editableSchemaName }) }}
          </div>
        </template>
      </div>

      <!-- Step 4: Browse Library -->
      <div v-if="currentStep === 4" class="space-y-4">
        <div v-if="loadingLibrary" class="grid grid-cols-1 gap-3 sm:grid-cols-2" aria-hidden="true">
          <SkeletonBlock v-for="n in 4" :key="n" height-class="h-24 w-full" />
        </div>
        <ErrorAlert v-else-if="libraryError" :message="libraryError" :on-retry="loadLibrary" />
        <EmptyState v-else-if="installableLibraryItems.length === 0" variant="bare" :title="$t('views.OnboardingWizard.no_library_items')" />
        <div v-else class="space-y-2">
          <div class="flex items-center gap-3">
            <Input id="onboardingwizard-library-search"
              v-model="librarySearch"
              type="text"
              :aria-label="$t('views.OnboardingWizard.search_library')"
              :placeholder="$t('views.OnboardingWizard.filter_items')"
              data-testid="onboarding-wizard-library-search"
              class="flex-1 rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <Select
  :aria-label="$t('views.OnboardingWizard.filter_by_type')"
  v-model="libraryTypeFilter"
  :placeholder="$t('views.OnboardingWizard.all_types')"
  data-testid="onboarding-wizard-library-type-filter"
  :options="[{ value: 'library_collection', label: $t('views.OnboardingWizard.library_collections') }, { value: 'pipeline_template', label: $t('views.OnboardingWizard.pipeline_templates') }, { value: 'workflow', label: $t('views.OnboardingWizard.workflows') }]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
          </div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <button type="button"
              v-for="item in filteredLibraryItems"
              :key="item.id"
              data-testid="onboarding-wizard-library-item"
              class="w-full rounded-lg border p-4 text-left transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :class="wizardState.selectedLibraryItemId === item.id ? 'border-primary bg-primary/5' : 'border-input'"
              @click="wizardState.selectedLibraryItemId = wizardState.selectedLibraryItemId === item.id ? null : item.id"
            >
              <div class="flex items-start justify-between">
                <div>
                  <span class="inline-block rounded bg-muted px-1.5 py-0.5 text-xs font-medium text-muted-foreground">{{ item.primitive_type }}</span>
                  <h4 class="mt-1 text-sm font-medium">{{ item.name }}</h4>
                  <p v-if="item.description" class="mt-0.5 text-xs text-muted-foreground line-clamp-2">{{ item.description }}</p>
                </div>
                <div v-if="wizardState.selectedLibraryItemId === item.id" class="mt-1">
                  <Check class="h-5 w-5 text-primary-text" aria-hidden="true" />
                </div>
              </div>
              <div v-if="item.tags && item.tags.length > 0" class="mt-2 flex flex-wrap gap-1">
                <span v-for="tag in item.tags.slice(0, 3)" :key="tag" class="rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground">{{ tag }}</span>
              </div>
            </button>
          </div>
        </div>
      </div>

      <!-- Step 5: Wire Pipeline -->
      <div v-if="currentStep === 5" class="space-y-4">
        <div>
          <Field id="onboardingwizard-field-2" :label="$t('views.OnboardingWizard.pipeline_name')">
            <Input
              v-model="wizardState.pipelineName"
              type="text"
              :aria-label="$t('views.OnboardingWizard.pipeline_name')"
              data-testid="onboarding-wizard-pipeline-name"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.OnboardingWizard.pipeline_name_placeholder')"
            />
          </Field>
        </div>
        <div>
          <label for="onboardingwizard-field-1" class="mb-1 block text-sm font-medium">{{ $t('views.OnboardingWizard.description') }}</label>
          <textarea id="onboardingwizard-field-1"
            v-model="wizardState.pipelineDescription"
            rows="3"
            data-testid="onboarding-wizard-pipeline-description"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            :placeholder="$t('views.OnboardingWizard.pipeline_description_placeholder')"
          />
        </div>
        <div v-if="selectedInstallableItem" class="rounded-lg bg-muted p-3">
          <p class="text-xs text-muted-foreground">{{ $t('views.OnboardingWizard.selected_library_item') }}</p>
          <p class="text-sm font-medium">{{ selectedInstallableItem.name }}</p>
          <p v-if="selectedInstallableItem.description" class="text-xs text-muted-foreground">{{ selectedInstallableItem.description }}</p>
        </div>
        <div class="flex items-center gap-2">
          <Button :disabled="!wizardState.pipelineName.trim() || creatingPipeline" data-testid="onboarding-wizard-create-pipeline" @click="createPipeline">
            {{ creatingPipeline ? $t('views.OnboardingWizard.creating') : $t('views.OnboardingWizard.create_pipeline') }}
          </Button>
        </div>
        <ErrorAlert v-if="pipelineCreateError" :message="pipelineCreateError" :on-retry="createPipeline" />
        <div v-if="wizardState.createdPipelineId" class="rounded-lg bg-success/10 p-3 text-sm text-success-text">
          {{ $t('views.OnboardingWizard.pipeline_label') }} "{{ wizardState.createdPipelineName || wizardState.pipelineName }}" {{ $t('views.OnboardingWizard.created_suffix') }}.
        </div>
        <div
          v-if="wizardState.materialisedReadiness && !wizardState.materialisedReadiness.runnable"
          class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning-text"
          aria-live="polite"
        >
          <p class="font-medium">{{ $t('views.OnboardingWizard.not_ready_to_run') }}</p>
          <ul class="mt-2 list-disc space-y-1 pl-5">
            <li v-for="requirement in wizardState.materialisedReadiness.unmet" :key="`${requirement.code}-${requirement.detail}`">
              {{ requirement.detail }}
            </li>
          </ul>
        </div>
        <div v-if="wizardState.materialisedWarnings.length > 0" class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning-text" aria-live="polite">
          <p class="font-medium">{{ $t('views.CollectionDetail.install_warnings_title') }}</p>
          <ul class="mt-2 list-disc space-y-1 pl-5">
            <li v-for="warning in wizardState.materialisedWarnings" :key="warning">{{ warning }}</li>
          </ul>
        </div>
      </div>

      <!-- Step 6: Telemetry Opt-In (FAR-1131) -->
      <div v-if="currentStep === 6" class="space-y-4">
        <div v-if="telemetryLoading" class="space-y-3 py-4" aria-hidden="true">
          <SkeletonBlock height-class="h-16 w-full" />
        </div>
        <div v-else>
          <div class="rounded-lg border border-dashed p-6 text-center">
            <div class="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded-full bg-primary/10">
              <ChartLine class="h-6 w-6 text-primary-text" :stroke-width="1.5" aria-hidden="true" />
            </div>
            <h3 class="text-lg font-semibold">{{ $t('views.OnboardingWizard.telemetry_heading') }}</h3>
            <p class="mt-2 text-sm text-muted-foreground">
              {{ $t('views.OnboardingWizard.telemetry_description') }}
            </p>
            <p class="mt-2 text-sm text-muted-foreground">
              {{ $t('views.OnboardingWizard.telemetry_what_sent') }}
            </p>
            <ul class="mx-auto mt-3 max-w-md space-y-1 text-left text-sm text-muted-foreground">
              <li class="flex items-start gap-2">
                <span class="mt-0.5 text-primary-text" aria-hidden="true">&#8226;</span>
                {{ $t('views.OnboardingWizard.telemetry_item_pipeline_runs') }}
              </li>
              <li class="flex items-start gap-2">
                <span class="mt-0.5 text-primary-text" aria-hidden="true">&#8226;</span>
                {{ $t('views.OnboardingWizard.telemetry_item_error_rates') }}
              </li>
              <li class="flex items-start gap-2">
                <span class="mt-0.5 text-primary-text" aria-hidden="true">&#8226;</span>
                {{ $t('views.OnboardingWizard.telemetry_item_feature_usage') }}
              </li>
            </ul>
            <p class="mt-3 text-xs text-muted-foreground">
              {{ $t('views.OnboardingWizard.telemetry_no_pii') }}
            </p>
            <p v-if="telemetryForbidden" data-testid="onboarding-wizard-telemetry-forbidden" class="mt-3 text-xs text-muted-foreground">
              {{ $t('views.OnboardingWizard.telemetry_admin_only') }}
            </p>
            <p v-else-if="telemetryEnabled !== null" data-testid="onboarding-wizard-telemetry-status" class="mt-3 text-xs text-muted-foreground">
              {{ telemetryEnabled ? $t('views.OnboardingWizard.telemetry_current_on') : $t('views.OnboardingWizard.telemetry_current_off') }}
            </p>
            <ErrorAlert
              v-if="telemetryError"
              class="mt-3"
              :message="telemetryError"
              :on-retry="telemetryRetry"
              role="alert"
              aria-live="assertive"
            />
            <Notice v-if="telemetrySaved" variant="success" live="polite" :icon="false" padding="sm" class="mt-3 text-sm" data-testid="onboarding-wizard-telemetry-saved">
              {{ $t('views.OnboardingWizard.telemetry_enabled_success') }}
            </Notice>
            <div class="mt-6 flex items-center justify-center gap-3">
              <Button
                v-if="!telemetryForbidden"
                :disabled="telemetrySaving"
                data-testid="onboarding-wizard-telemetry-enable"
                @click="saveTelemetry(true)"
              >
                {{ $t('views.OnboardingWizard.telemetry_enable') }}
              </Button>
              <Button variant="secondary"
                :disabled="telemetrySaving"
                data-testid="onboarding-wizard-telemetry-skip"
                class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                @click="nextStep"
              >
                {{ $t('views.OnboardingWizard.telemetry_skip') }}
              </Button>
            </div>
            <p class="mt-3 text-xs text-muted-foreground">
              {{ $t('views.OnboardingWizard.telemetry_can_change_later') }}
            </p>
          </div>
        </div>
      </div>

      <!-- Step 7: Done -->
      <div v-if="currentStep === 7" class="space-y-6 py-4 text-center">
        <div class="mx-auto flex h-16 w-16 items-center justify-center rounded-full bg-success/10">
          <Check class="h-8 w-8 text-success-text" aria-hidden="true" />
        </div>
        <h3 class="text-2xl font-bold">{{ $t('views.OnboardingWizard.all_set') }}</h3>
        <p class="text-muted-foreground">
          {{ $t('views.OnboardingWizard.your_pipeline_has_been_created') }} <strong>{{ wizardState.createdPipelineName || wizardState.pipelineName }}</strong>
          {{ pipelineRunnable ? $t('views.OnboardingWizard.and_ready_to_run') : '' }}.
          {{ $t('views.OnboardingWizard.heres_what_was_accomplished') }}
        </p>
        <ul class="mx-auto max-w-sm space-y-2 text-left text-sm">
          <li v-if="wizardState.connectorName" class="flex items-center gap-2 text-muted-foreground">
            <Check class="h-4 w-4 shrink-0 text-success-text" aria-hidden="true" />
            {{ $t('views.OnboardingWizard.connected') }} <strong>{{ wizardState.connectorName }}</strong>
          </li>
          <li v-if="wizardState.draftSchema" class="flex items-center gap-2 text-muted-foreground">
            <Check class="h-4 w-4 shrink-0 text-success-text" aria-hidden="true" />
            {{ $t('views.OnboardingWizard.inferred_schema') }} <strong>{{ wizardState.draftSchema.name }}</strong>
          </li>
          <li v-if="wizardState.publishedSchemaId" class="flex items-center gap-2 text-muted-foreground">
            <Check class="h-4 w-4 shrink-0 text-success-text" aria-hidden="true" />
            {{ $t('views.OnboardingWizard.published_to_schema_registry') }}
          </li>
          <li v-if="wizardState.selectedLibraryItemId" class="flex items-center gap-2 text-muted-foreground">
            <Check class="h-4 w-4 shrink-0 text-success-text" aria-hidden="true" />
            {{ $t('views.OnboardingWizard.selected_library_item') }}
          </li>
          <li v-if="wizardState.createdPipelineId" class="flex items-center gap-2 text-muted-foreground">
            <Check class="h-4 w-4 shrink-0 text-success-text" aria-hidden="true" />
            {{ $t('views.OnboardingWizard.pipeline_label') }} <strong>{{ wizardState.createdPipelineName || wizardState.pipelineName }}</strong> {{ $t('views.OnboardingWizard.created_suffix') }}
          </li>
        </ul>
        <div
          v-if="wizardState.materialisedReadiness && !wizardState.materialisedReadiness.runnable"
          class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-left text-sm text-warning-text"
          aria-live="polite"
        >
          <p class="font-medium">{{ $t('views.OnboardingWizard.not_ready_to_run') }}</p>
          <ul class="mt-2 list-disc space-y-1 pl-5">
            <li v-for="requirement in wizardState.materialisedReadiness.unmet" :key="`${requirement.code}-${requirement.detail}`">
              {{ requirement.detail }}
            </li>
          </ul>
        </div>
        <div v-if="wizardState.materialisedWarnings.length > 0" class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-left text-sm text-warning-text" aria-live="polite">
          <p class="font-medium">{{ $t('views.CollectionDetail.install_warnings_title') }}</p>
          <ul class="mt-2 list-disc space-y-1 pl-5">
            <li v-for="warning in wizardState.materialisedWarnings" :key="warning">{{ warning }}</li>
          </ul>
        </div>
        <div class="flex items-center justify-center gap-3 pt-4">
          <Button
            v-if="pipelineRunnable"
            :disabled="runningPipeline"
            data-testid="onboarding-wizard-run-pipeline-now"
            @click="runPipeline"
          >
            {{ runningPipeline ? $t('views.OnboardingWizard.starting') : $t('views.OnboardingWizard.run_pipeline_now') }}
          </Button>
          <router-link
            :to="{ name: 'dashboard' }"
            data-testid="onboarding-wizard-go-to-dashboard"
            class="rounded-lg border border-input bg-background px-6 py-2.5 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {{ $t('views.OnboardingWizard.go_to_dashboard') }}
          </router-link>
        </div>
        <div v-if="emptyRunWarning" class="rounded-lg bg-warning/10 border border-warning/30 p-3 text-sm text-warning-text" data-testid="onboarding-wizard-run-empty-warning">
          {{ emptyRunWarning }}
        </div>
        <div v-if="runResult" class="rounded-lg bg-success/10 p-3 text-sm text-success-text">
          {{ $t('views.OnboardingWizard.pipeline_started') }} <router-link :to="{ name: 'dashboard' }" data-testid="onboarding-wizard-view-runs" class="underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">{{ $t('views.OnboardingWizard.view_runs_on_dashboard') }}</router-link>.
        </div>
        <ErrorAlert v-if="pipelineRunError" :message="pipelineRunError" :on-retry="runPipeline" />
      </div>
    </BaseCard>

    <div v-if="currentStep < 7" class="flex items-center justify-between">
      <div>
        <Button variant="secondary"
          v-if="currentStep > 0"
          data-testid="onboarding-wizard-previous"
          class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="prevStep"
        >
          {{ $t('views.OnboardingWizard.previous') }}
        </Button>
      </div>
      <div class="flex items-center gap-3">
        <button type="button"
          v-if="currentStep > 0 && currentStep < 6"
          data-testid="onboarding-wizard-skip-to-end"
          class="text-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="skipToEnd"
        >
          {{ $t('views.OnboardingWizard.skip_to_end') }}
        </button>
        <Button :disabled="!canProceed" data-testid="onboarding-wizard-next" @click="nextStep">
          {{ currentStep === 6 ? $t('views.OnboardingWizard.finish') : $t('views.OnboardingWizard.next') }}
        </Button>
      </div>
    </div>
    </template>

    <!-- FAR-2842: first-run fast path. Pre-selected outcome, model backend only. -->
    <BaseCard v-else padding="lg" elevation="sm">
      <header class="mb-6">
        <h2 class="text-xl font-semibold">{{ $t('views.OnboardingWizard.first_run_title') }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_subtitle') }}</p>
      </header>

      <div v-if="modelBackendCheck === 'loading'" class="space-y-3 py-4" aria-hidden="true">
        <SkeletonBlock height-class="h-16 w-full" />
      </div>

      <ErrorAlert
        v-else-if="modelBackendCheck === 'error'"
        :message="`${$t('views.OnboardingWizard.first_run_model_check_failed')}${modelBackendError ?? ''}`"
        :on-retry="checkModelBackend"
      />

      <!-- The single prerequisite: a model backend, and nothing else. -->
      <div
        v-else-if="modelBackendCheck === 'missing'"
        class="rounded-lg border border-warning/30 bg-warning/10 p-4 text-sm text-warning-text"
        data-testid="onboarding-wizard-first-run-needs-backend"
        aria-live="polite"
      >
        <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_needs_backend_title') }}</p>
        <p class="mt-1">{{ $t('views.OnboardingWizard.first_run_needs_backend_body') }}</p>
        <div class="mt-3 flex flex-wrap items-center gap-3">
          <router-link
            :to="{ name: 'admin-model-backends' }"
            data-testid="onboarding-wizard-first-run-add-backend"
            class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {{ $t('views.OnboardingWizard.first_run_add_backend') }}
          </router-link>
          <Button variant="secondary" data-testid="onboarding-wizard-first-run-full-setup" @click="exitFirstRunToFullSetup">
            {{ $t('views.OnboardingWizard.first_run_use_full_setup') }}
          </Button>
        </div>
      </div>

      <template v-else-if="modelBackendCheck === 'present'">
        <!-- In flight: creating the pipeline, then running the agent. -->
        <div
          v-if="firstRunPhase === 'running'"
          class="space-y-3 py-6 text-center"
          data-testid="onboarding-wizard-first-run-running"
          aria-live="polite"
        >
          <p class="text-sm font-medium">{{ firstRunRunningTitle }}</p>
          <p class="text-sm text-muted-foreground">{{ firstRunRunningBody }}</p>
          <router-link
            v-if="firstRunRunId"
            :to="{ name: 'run-detail', params: { id: firstRunRunId } }"
            data-testid="onboarding-wizard-first-run-open-run"
            class="inline-block text-sm text-primary-text underline"
          >
            {{ $t('views.OnboardingWizard.first_run_open_run') }}
          </router-link>
        </div>

        <!-- Polling budget spent but the run is still live: hand off, never claim done. -->
        <div
          v-else-if="firstRunPhase === 'handed_off'"
          class="space-y-3 rounded-lg border border-warning/30 bg-warning/10 p-4 text-sm text-warning-text"
          data-testid="onboarding-wizard-first-run-handoff"
          aria-live="polite"
        >
          <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_handoff_title') }}</p>
          <p>{{ $t('views.OnboardingWizard.first_run_handoff_body') }}</p>
          <p>
            <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_status_label') }}:</span>
            <span data-testid="onboarding-wizard-first-run-status">{{ firstRunRunRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}</span>
          </p>
          <router-link
            v-if="firstRunRunId"
            :to="{ name: 'run-detail', params: { id: firstRunRunId } }"
            data-testid="onboarding-wizard-first-run-open-run"
            class="inline-block text-primary-text underline"
          >
            {{ $t('views.OnboardingWizard.first_run_open_run') }}
          </router-link>
        </div>

        <!-- Complete: the real run record, the gate result, and what happens next. -->
        <div v-else-if="firstRunPhase === 'done'" class="space-y-4" data-testid="onboarding-wizard-first-run-result">
          <div
            class="rounded-lg p-4 text-sm"
            :class="firstRunResultToneClass"
            aria-live="polite"
          >
            <p class="font-medium">{{ firstRunResultTitle }}</p>
            <p class="mt-1">{{ firstRunResultBody }}</p>
          </div>

          <dl class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div class="rounded-lg border p-3">
              <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_status_label') }}</dt>
              <dd class="mt-1 text-sm font-medium" data-testid="onboarding-wizard-first-run-status">
                {{ firstRunRunRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}
              </dd>
            </div>
            <div class="rounded-lg border p-3">
              <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_label') }}</dt>
              <dd class="mt-1 text-sm font-medium" data-testid="onboarding-wizard-first-run-usage">
                <template v-if="firstRunHasUsage">
                  <span v-if="firstRunCostUsd !== null">{{ firstRunCostText }}</span>
                  <span v-if="firstRunTokenCount !== null" class="text-muted-foreground">
                    {{ $t('views.OnboardingWizard.first_run_tokens', { count: firstRunTokenCount }) }}
                  </span>
                </template>
                <span v-else class="text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_not_reported') }}</span>
              </dd>
            </div>
            <div class="rounded-lg border p-3 sm:col-span-2">
              <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_gate_label') }}</dt>
              <dd class="mt-1 text-sm" data-testid="onboarding-wizard-first-run-gate">
                <p>
                  <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_readiness_gate') }}:</span>
                  {{ firstRunReadinessRunnable ? $t('views.OnboardingWizard.first_run_gate_passed') : $t('views.OnboardingWizard.first_run_gate_blocked') }}
                </p>
                <p class="mt-1">
                  <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_runtime_gate') }}:</span>
                  {{ firstRunRunRecord?.gate_fired ? $t('views.OnboardingWizard.first_run_gate_fired') : $t('views.OnboardingWizard.first_run_gate_not_fired') }}
                </p>
                <ul v-if="firstRunGuardrailEntries.length > 0" class="mt-1 list-disc space-y-1 pl-5 text-muted-foreground">
                  <li v-for="[name, count] in firstRunGuardrailEntries" :key="name">{{ name }}: {{ count }}</li>
                </ul>
              </dd>
            </div>
            <div class="rounded-lg border p-3 sm:col-span-2">
              <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_result_label') }}</dt>
              <dd class="mt-1 whitespace-pre-wrap break-words text-sm" data-testid="onboarding-wizard-first-run-output">
                {{ firstRunResultPreview || $t('views.OnboardingWizard.first_run_result_not_reported') }}
              </dd>
            </div>
          </dl>

          <div class="rounded-lg bg-muted p-4 text-sm">
            <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_next_title') }}</p>
            <p class="mt-1 text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_next_body') }}</p>
            <div class="mt-3 flex flex-wrap items-center gap-3">
              <router-link
                v-if="firstRunRunId"
                :to="{ name: 'run-detail', params: { id: firstRunRunId } }"
                data-testid="onboarding-wizard-first-run-view-run"
                class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {{ $t('views.OnboardingWizard.first_run_view_run') }}
              </router-link>
              <Button data-testid="onboarding-wizard-first-run-add-bundle" @click="exitFirstRunToLibrary">
                {{ $t('views.OnboardingWizard.first_run_add_bundle') }}
              </Button>
              <router-link
                :to="{ name: 'dashboard' }"
                data-testid="onboarding-wizard-first-run-dashboard"
                class="text-sm text-muted-foreground hover:text-foreground underline"
              >
                {{ $t('views.OnboardingWizard.first_run_go_dashboard') }}
              </router-link>
            </div>
          </div>
        </div>

        <!-- Idle / creating / error: the pre-selected outcome + spec + run button. -->
        <div v-else class="space-y-4">
          <div class="rounded-lg border p-4">
            <span class="inline-block rounded bg-muted px-1.5 py-0.5 text-xs font-medium text-muted-foreground">
              {{ $t('views.OnboardingWizard.first_run_outcome_badge') }}
            </span>
            <h3 class="mt-2 text-base font-semibold" data-testid="onboarding-wizard-first-run-outcome-title">
              {{ $t('views.OnboardingWizard.first_run_outcome_title') }}
            </h3>
            <p class="mt-1 text-sm text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_outcome_body') }}</p>
            <ul class="mt-2 list-disc space-y-1 pl-5 text-sm text-muted-foreground">
              <li>{{ $t('views.OnboardingWizard.first_run_outcome_point_backend') }}</li>
              <li>{{ $t('views.OnboardingWizard.first_run_outcome_point_no_connector') }}</li>
            </ul>
          </div>

          <div
            v-if="firstRunReadiness && !firstRunReadiness.runnable"
            class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning-text"
            data-testid="onboarding-wizard-first-run-blocked"
            aria-live="polite"
          >
            <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_blocked_title') }}</p>
            <ul class="mt-2 list-disc space-y-1 pl-5">
              <li v-for="requirement in firstRunReadiness.unmet" :key="`${requirement.code}-${requirement.detail}`">
                {{ requirement.detail }}
              </li>
            </ul>
          </div>

          <div>
            <label for="onboarding-first-run-spec" class="mb-1 block text-sm font-medium">{{ $t('views.OnboardingWizard.first_run_spec_label') }}</label>
            <textarea
              id="onboarding-first-run-spec"
              v-model="firstRunSpec"
              rows="6"
              data-testid="onboarding-wizard-first-run-spec"
              class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :placeholder="$t('views.OnboardingWizard.first_run_spec_placeholder')"
            />
          </div>

          <div class="flex flex-wrap items-center gap-3">
            <Button :disabled="!firstRunSpec.trim() || firstRunStarting || !firstRunReadinessRunnable" data-testid="onboarding-wizard-first-run-start" @click="runFirstRun">
              {{ firstRunStarting ? $t('views.OnboardingWizard.first_run_creating') : $t('views.OnboardingWizard.first_run_start') }}
            </Button>
            <button
              type="button"
              data-testid="onboarding-wizard-first-run-full-setup"
              class="text-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              @click="exitFirstRunToFullSetup"
            >
              {{ $t('views.OnboardingWizard.first_run_use_full_setup') }}
            </button>
          </div>

          <ErrorAlert
            v-if="firstRunPhase === 'error'"
            :message="firstRunMissingWorkflow
              ? $t('views.OnboardingWizard.first_run_workflow_missing')
              : (firstRunError ?? $t('views.OnboardingWizard.first_run_failed'))"
            :on-retry="runFirstRun"
          />
        </div>
      </template>
    </BaseCard>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { Check, ChartLine, Layers } from '@lucide/vue'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'
import PageHeader from '../components/shared/PageHeader.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import SkeletonBlock from '../components/shared/SkeletonBlock.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import { formatApiError } from '../lib/api/formatError'
import { useProductAnalytics } from '../composables/useProductAnalytics'
import { ANALYTICS_EVENTS } from '../composables/productAnalyticsEvents'
import { useFirstRun } from '../composables/useFirstRun'
import Button from '../components/ui/Button.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Select from '../components/shared/AppSelect.vue'

type ConnectorItem = components['schemas']['ConnectorResponse']
type Readiness = components['schemas']['LibraryReadinessResponse']
type OnboardingPipelineResponse = components['schemas']['OnboardingPipelineResponse']

interface DraftSchema {
  name: string
  description: string | null
  fields: Array<{name: string; type: string; required: boolean; description: string | null}>
}

const { t } = useI18n()

const steps = computed(() => [
  { title: t('views.OnboardingWizard.welcome'), subtitle: t('views.OnboardingWizard.get_started_with_sdlc_onboarding') },
  { title: t('views.OnboardingWizard.connect_tools'), subtitle: t('views.OnboardingWizard.select_a_connector_instance_github_jira_filesystem') },
  { title: t('views.OnboardingWizard.run_inference'), subtitle: t('views.OnboardingWizard.infer_a_schema_from_your_connected_data_source') },
  { title: t('views.OnboardingWizard.review_schemas'), subtitle: t('views.OnboardingWizard.review_edit_and_confirm_the_inferred_schema') },
  { title: t('views.OnboardingWizard.browse_library'), subtitle: t('views.OnboardingWizard.find_compatible_agents_and_blueprints') },
  { title: t('views.OnboardingWizard.wire_pipeline'), subtitle: t('views.OnboardingWizard.name_describe_and_create_your_pipeline') },
  { title: t('views.OnboardingWizard.telemetry_title'), subtitle: t('views.OnboardingWizard.telemetry_subtitle') },
  { title: t('views.OnboardingWizard.done'), subtitle: t('views.OnboardingWizard.your_pipeline_is_ready_to_run') },
])

const currentStep = ref(0)

const { track } = useProductAnalytics()

// FAR-2842: the first-run fast path. A pre-selected outcome (run an agent on a
// spec with the no-connector Simplest Workflow) that needs only a model
// backend. It is a distinct surface rendered in place of the step wizard, so a
// new user can reach a real completed run without a connector or a schema while
// the full wizard stays one click away.
const {
  modelBackendCheck,
  modelBackendError,
  phase: firstRunPhase,
  error: firstRunError,
  missingWorkflow: firstRunMissingWorkflow,
  spec: firstRunSpec,
  readiness: firstRunReadiness,
  readinessRunnable: firstRunReadinessRunnable,
  runId: firstRunRunId,
  runRecord: firstRunRunRecord,
  runResult: firstRunIo,
  starting: firstRunStarting,
  checkModelBackend,
  startFirstRun,
  reset: resetFirstRun,
  dispose: disposeFirstRun,
} = useFirstRun()

const firstRunActive = ref(false)

const wizardState = reactive({
  connectorId: '',
  connectorName: '',
  resourceType: '',
  sampleQuery: '',
  draftSchema: null as DraftSchema | null,
  rawDefinitionJson: null as Record<string, unknown> | null,
  publishedSchemaId: null as string | null,
  selectedLibraryItemId: null as string | null,
  pipelineName: '',
  pipelineDescription: '',
  createdPipelineId: null as string | null,
  createdPipelineName: null as string | null,
  materialisedReadiness: null as Readiness | null,
  materialisedWarnings: [] as string[],
  materialisedBundleVersion: null as string | null,
  materialisedInstalledEntities: [] as Array<Record<string, unknown>>,
})

const connectors = ref<ConnectorItem[]>([])
const loadingConnectors = ref(false)
const connectorsError = ref<string | null>(null)

const inferring = ref(false)
const inferError = ref<string | null>(null)

const savingSchema = ref(false)
const schemaSaveError = ref<string | null>(null)
const editableSchemaName = ref('')
const editableSchemaDescription = ref('')

interface LibraryPrimitive {
  id: string
  primitive_type: string
  name: string
  description: string | null
  tags: string[]
  visibility: string
}

// Only these primitive types can be materialised into a pipeline by the
// onboarding endpoint (backend `_INSTALLABLE_PRIMITIVE_TYPES`); anything else
// is a 422. The wizard must therefore never offer — or send — the rest.
const INSTALLABLE_PRIMITIVE_TYPES = ['library_collection', 'pipeline_template', 'workflow'] as const

function isInstallableItem(item: LibraryPrimitive): boolean {
  return (INSTALLABLE_PRIMITIVE_TYPES as readonly string[]).includes(item.primitive_type)
}

const libraryItems = ref<LibraryPrimitive[]>([])
const loadingLibrary = ref(false)
const libraryError = ref<string | null>(null)
const librarySearch = ref('')
const libraryTypeFilter = ref('')

const creatingPipeline = ref(false)
const pipelineCreateError = ref<string | null>(null)

const runningPipeline = ref(false)
const pipelineRunError = ref<string | null>(null)
const runResult = ref<string | null>(null)
const confirmEmptyRun = ref(false)
const emptyRunWarning = ref<string | null>(null)

// Telemetry opt-in state (FAR-1131)
const telemetryLoading = ref(false)
const telemetrySaving = ref(false)
const telemetryError = ref<string | null>(null)
const telemetryRetry = ref<(() => void) | undefined>(undefined)
const telemetryEnabled = ref<boolean | null>(null)
const telemetrySaved = ref(false)
const telemetryForbidden = ref(false)

const canProceed = computed(() => {
  switch (currentStep.value) {
    case 0: return true
    case 1: return !!wizardState.connectorId
    case 2: return !!wizardState.draftSchema
    case 3: return !!wizardState.publishedSchemaId
    case 4: return true
    case 5: return !!wizardState.createdPipelineId
    case 6: return true // telemetry step — always proceed
    default: return false
  }
})

const installableLibraryItems = computed(() => libraryItems.value.filter(isInstallableItem))

const filteredLibraryItems = computed(() => {
  let items = installableLibraryItems.value
  if (libraryTypeFilter.value) {
    items = items.filter(i => i.primitive_type === libraryTypeFilter.value)
  }
  if (librarySearch.value) {
    const q = librarySearch.value.toLowerCase()
    items = items.filter(i => i.name.toLowerCase().includes(q) || i.description?.toLowerCase().includes(q))
  }
  return items
})

const selectedInstallableItem = computed(() => {
  const selected = wizardState.selectedLibraryItemId
    ? libraryItems.value.find(i => i.id === wizardState.selectedLibraryItemId)
    : undefined
  return selected && isInstallableItem(selected) ? selected : null
})

// A materialised pipeline carries a readiness verdict; the legacy empty-pipeline
// path has none. Both the Done copy and the Run affordance must read the SAME
// answer, so a pipeline the panel reports as blocked is never claimed as ready.
const pipelineRunnable = computed(() =>
  !!wizardState.createdPipelineId
  && (!wizardState.materialisedReadiness || wizardState.materialisedReadiness.runnable),
)

function stepCircleClass(i: number): string {
  if (i < currentStep.value) return 'bg-primary text-primary-foreground'
  if (i === currentStep.value) return 'border-2 border-primary text-primary-text'
  return 'border-2 border-border text-muted-foreground'
}

async function loadConnectors() {
  loadingConnectors.value = true
  connectorsError.value = null
  try {
    const { data, error: err } = await api.GET('/api/v1/connectors')
    if (err) {
      connectorsError.value = `${t('views.OnboardingWizard.failed_to_load_connectors')}${formatApiError(err)}`
    } else if (data) {
      connectors.value = data.items
    }
  } catch (e: unknown) {
    connectorsError.value = `${t('views.OnboardingWizard.failed_to_load_connectors')}${formatApiError(e)}`
  } finally {
    loadingConnectors.value = false
  }
}

function extractFieldsFromDefinition(def: Record<string, unknown>): DraftSchema['fields'] {
  const properties = (def.properties as Record<string, unknown>) || {}
  const required = (def.required as string[]) || []
  return Object.entries(properties).map(([name, schema]) => {
    const s = schema as Record<string, unknown>
    return {
      name,
      type: (s.type as string) || 'string',
      required: required.includes(name),
      description: (s.description as string) || null,
    }
  })
}

async function inferSchema() {
  if (!wizardState.connectorId || !wizardState.resourceType.trim()) return
  inferring.value = true
  inferError.value = null
  wizardState.draftSchema = null
  wizardState.rawDefinitionJson = null
  try {
    const { data, error: err } = await api.POST('/api/v1/schemas/infer', {
      body: {
        connector_instance_id: wizardState.connectorId,
        sample_query: {
          resource: wizardState.resourceType.trim(),
          filters: {},
          limit: 200,
        },
      },
    })
    if (err) {
      inferError.value = `${t('views.OnboardingWizard.schema_inference_failed')}${formatApiError(err)}`
    } else if (data) {
      wizardState.rawDefinitionJson = data.definition_json
      wizardState.draftSchema = {
        name: data.suggestion_name,
        description: data.suggestion_description ?? null,
        fields: extractFieldsFromDefinition(data.definition_json),
      }
      editableSchemaName.value = data.suggestion_name
      editableSchemaDescription.value = data.suggestion_description ?? ''
    }
  } catch (e: unknown) {
    inferError.value = `${t('views.OnboardingWizard.schema_inference_failed')}${formatApiError(e)}`
  } finally {
    inferring.value = false
  }
}

async function saveSchema() {
  if (!wizardState.draftSchema) return
  savingSchema.value = true
  schemaSaveError.value = null
  try {
    const { data: schemaData, error: schemaErr } = await api.POST('/api/v1/schemas', {
      body: {
        name: editableSchemaName.value,
        description: editableSchemaDescription.value || null,
      },
    })
    if (schemaErr) {
      schemaSaveError.value = `${t('views.OnboardingWizard.save_failed')}${formatApiError(schemaErr)}`
      return
    }
    if (!schemaData) {
      schemaSaveError.value = t('views.OnboardingWizard.save_failed_no_response')
      return
    }

    const { error: versionErr } = await api.POST('/api/v1/schemas/{schema_id}/versions', {
      params: { path: { schema_id: schemaData.id } },
      body: {
        version: 'v1',
        version_number: 1,
        definition_json: wizardState.rawDefinitionJson || { type: 'object', properties: {} },
        published: true,
      },
    })
    if (versionErr) {
      schemaSaveError.value = `${t('views.OnboardingWizard.save_failed')}${formatApiError(versionErr)}`
      return
    }

    wizardState.publishedSchemaId = schemaData.id
  } catch (e: unknown) {
    schemaSaveError.value = `${t('views.OnboardingWizard.save_failed')}${formatApiError(e)}`
  } finally {
    savingSchema.value = false
  }
}

async function loadLibrary() {
  loadingLibrary.value = true
  libraryError.value = null
  try {
    const { data, error: err } = await api.GET('/api/v1/libraries', { params: { query: { page: 1, page_size: 50 } } })
    if (err) {
      libraryError.value = `${t('views.OnboardingWizard.failed_to_load_library')}${formatApiError(err)}`
    } else if (data) {
      libraryItems.value = data.items
    }
  } catch (e) {
    libraryError.value = `${t('views.OnboardingWizard.failed_to_load_library')}${formatApiError(e)}`
  } finally {
    loadingLibrary.value = false
  }
}

function storeMaterialisedPipeline(data: OnboardingPipelineResponse) {
  wizardState.createdPipelineId = data.pipeline_id
  wizardState.createdPipelineName = data.pipeline_name
  wizardState.materialisedReadiness = data.readiness
  wizardState.materialisedWarnings = data.warnings ?? []
  wizardState.materialisedBundleVersion = data.bundle_version
  wizardState.materialisedInstalledEntities = data.installed_entities
}

async function createPipeline() {
  if (!wizardState.pipelineName.trim()) return
  creatingPipeline.value = true
  pipelineCreateError.value = null
  try {
    const installable = selectedInstallableItem.value
    if (installable) {
      const { data, error: err } = await api.POST('/api/v1/libraries/{primitive_id}/onboarding-pipeline', {
        params: { path: { primitive_id: installable.id } },
        body: {
          name: wizardState.pipelineName.trim(),
          description: wizardState.pipelineDescription.trim() || null,
        },
      })
      if (err) {
        pipelineCreateError.value = `${t('views.OnboardingWizard.failed_to_create_pipeline')} ${formatApiError(err)}`
      } else if (data) {
        storeMaterialisedPipeline(data)
        track(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: data.pipeline_id })
      }
    } else {
      const { data, error: err } = await api.POST('/api/v1/pipelines', {
        body: {
          name: wizardState.pipelineName.trim(),
          description: wizardState.pipelineDescription.trim() || null,
          visibility: 'org',
          max_concurrent_runs: 10,
          lock_wait_timeout_seconds: 30,
          node_timeout_seconds: 300,
          default_autonomy_level: 'manual_approval',
          max_duration_seconds: 3600,
          stale_run_timeout_minutes: 30,
        },
      })
      if (err) {
        pipelineCreateError.value = `${t('views.OnboardingWizard.failed_to_create_pipeline')} ${formatApiError(err)}`
      } else if (data) {
        wizardState.createdPipelineId = data.id
        wizardState.createdPipelineName = data.name
        // The empty-pipeline path must not inherit a previous materialised
        // verdict: a stale readiness would hide Run on a pipeline that has no
        // graph to be blocked on.
        wizardState.materialisedReadiness = null
        wizardState.materialisedWarnings = []
        wizardState.materialisedBundleVersion = null
        wizardState.materialisedInstalledEntities = []
        track(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: data.id })
      }
    }
  } catch (e) {
    pipelineCreateError.value = `${t('views.OnboardingWizard.failed_to_create_pipeline')}${formatApiError(e)}`
  } finally {
    creatingPipeline.value = false
  }
}

async function runPipeline() {
  if (!wizardState.createdPipelineId) return
  if (wizardState.materialisedReadiness && !wizardState.materialisedReadiness.runnable) return
  // STATE-4: the wizard always starts a run with an empty input payload
  // (`input_payload: {}`), so the empty-payload confirmation applies to EVERY
  // pipeline — a materialised graph does not mean the operator supplied input.
  if (!confirmEmptyRun.value) {
    confirmEmptyRun.value = true
    emptyRunWarning.value = t('views.OnboardingWizard.no_input_empty_run_warning')
    return
  }
  emptyRunWarning.value = null
  confirmEmptyRun.value = false
  runningPipeline.value = true
  pipelineRunError.value = null
  runResult.value = null
  try {
    const { error: err } = await api.POST('/api/v1/runs', {
      body: {
        pipeline_id: wizardState.createdPipelineId,
        input_payload: {},
      },
    })
    if (err) {
      pipelineRunError.value = `${t('views.OnboardingWizard.failed_to_start_pipeline')}${formatApiError(err)}`
    } else {
      runResult.value = t('views.OnboardingWizard.pipeline_started')
    }
  } catch (e) {
    pipelineRunError.value = `${t('views.OnboardingWizard.failed_to_start_pipeline')}${formatApiError(e)}`
  } finally {
    runningPipeline.value = false
  }
}

// ---- First-run fast path (FAR-2842) ----

const firstRunCostUsd = computed<number | null>(() => {
  const record = firstRunRunRecord.value
  if (!record) return null
  // ``total_cost_usd`` is the run's own model spend; ``aggregate_cost_usd``
  // includes child runs. Show the first non-zero value, and if neither reports
  // a cost, leave it to the token figure rather than claim a fake $0.
  for (const raw of [record.total_cost_usd, record.aggregate_cost_usd]) {
    if (raw === null || raw === undefined || raw === '') continue
    const parsed = Number(raw)
    if (Number.isFinite(parsed) && parsed > 0) return parsed
  }
  return null
})

const firstRunCostText = computed<string>(() => {
  const value = firstRunCostUsd.value
  if (value === null) return ''
  const fixed = value.toFixed(6).replace(/0+$/, '').replace(/\.$/, '')
  return `$${fixed}`
})

const firstRunTokenCount = computed<number | null>(() => {
  // The run detail endpoint serialises token usage as ``{ total_tokens }``
  // (``_resolve_token_consumption`` in the runs route). Reading
  // ``total``/``input``/``output`` would always render "Not reported".
  const usage = firstRunRunRecord.value?.token_consumption as
    | { total_tokens?: unknown }
    | null
    | undefined
  const total = usage?.total_tokens
  return typeof total === 'number' && total > 0 ? total : null
})

const firstRunHasUsage = computed(
  () => firstRunCostUsd.value !== null || firstRunTokenCount.value !== null,
)

type FirstRunOutcome = 'complete' | 'failed' | 'cancelled' | 'other'

const firstRunOutcome = computed<FirstRunOutcome>(() => {
  const status = firstRunRunRecord.value?.status
  if (status === 'complete') return 'complete'
  if (status === 'failed') return 'failed'
  if (status === 'cancelled') return 'cancelled'
  return 'other'
})

const firstRunResultToneClass = computed(() =>
  firstRunOutcome.value === 'complete'
    ? 'bg-success/10 text-success-text'
    : 'border border-warning/30 bg-warning/10 text-warning-text',
)

const firstRunResultTitle = computed(() => {
  switch (firstRunOutcome.value) {
    case 'complete':
      return t('views.OnboardingWizard.first_run_done_title')
    case 'failed':
      return t('views.OnboardingWizard.first_run_failed_title')
    case 'cancelled':
      return t('views.OnboardingWizard.first_run_cancelled_title')
    default:
      return t('views.OnboardingWizard.first_run_terminal_title')
  }
})

const firstRunResultBody = computed(() => {
  switch (firstRunOutcome.value) {
    case 'complete':
      return t('views.OnboardingWizard.first_run_done_body')
    case 'failed':
      return t('views.OnboardingWizard.first_run_failed_body')
    case 'cancelled':
      return t('views.OnboardingWizard.first_run_cancelled_body')
    default:
      return t('views.OnboardingWizard.first_run_terminal_body')
  }
})

const firstRunRunningTitle = computed(() =>
  firstRunRunRecord.value?.status === 'pending'
    ? t('views.OnboardingWizard.first_run_queued_title')
    : t('views.OnboardingWizard.first_run_running_title'),
)

const firstRunRunningBody = computed(() =>
  firstRunRunRecord.value?.status === 'pending'
    ? t('views.OnboardingWizard.first_run_queued_body')
    : t('views.OnboardingWizard.first_run_running_body'),
)

function firstRunTextFromValue(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>
    for (const key of ['output', 'text', 'result', 'message']) {
      const candidate = record[key]
      if (typeof candidate === 'string' && candidate.trim()) return candidate.trim()
    }
    try {
      return JSON.stringify(value)
    } catch {
      return ''
    }
  }
  return ''
}

const firstRunResultPreview = computed<string>(() => {
  const outputs = firstRunIo.value?.outputs_json
  if (!outputs) return ''
  for (const entry of Object.values(outputs)) {
    const text = firstRunTextFromValue(entry)
    if (text) return text.length > 1600 ? `${text.slice(0, 1600)}…` : text
  }
  return ''
})

const firstRunGuardrailEntries = computed<Array<[string, number]>>(() => {
  const summary = firstRunRunRecord.value?.guardrail_summary
  if (!summary) return []
  return Object.entries(summary).filter(([, count]) => typeof count === 'number')
})

function enterFirstRun() {
  firstRunActive.value = true
  void checkModelBackend()
}

function runFirstRun() {
  void startFirstRun(firstRunSpec.value)
}

function exitFirstRunToFullSetup() {
  firstRunActive.value = false
  resetFirstRun()
  currentStep.value = 1
}

function exitFirstRunToLibrary() {
  firstRunActive.value = false
  resetFirstRun()
  currentStep.value = 4
}

function nextStep() {
  if (currentStep.value < steps.value.length - 1) {
    currentStep.value++
  }
}

function prevStep() {
  if (currentStep.value > 0) {
    currentStep.value--
  }
}

function skipToEnd() {
  currentStep.value = steps.value.length - 1
}

// Telemetry opt-in functions (FAR-1131)

async function loadTelemetryStatus() {
  telemetryLoading.value = true
  telemetryError.value = null
  telemetryRetry.value = undefined
  telemetryForbidden.value = false
  try {
    const { data, error: err, response } = await api.GET('/api/v1/admin/telemetry')
    if (response?.status === 403) {
      // Non-system-admins cannot read the deployment-wide toggle; surface a
      // softer note and hide the action instead of a raw 403 alert.
      telemetryForbidden.value = true
    } else if (err) {
      telemetryError.value = formatApiError(err)
      telemetryRetry.value = loadTelemetryStatus
    } else if (data && typeof data.enabled === 'boolean') {
      telemetryEnabled.value = data.enabled
    }
  } catch (e: unknown) {
    telemetryError.value = formatApiError(e)
    telemetryRetry.value = loadTelemetryStatus
  } finally {
    telemetryLoading.value = false
  }
}

async function saveTelemetry(enabled: boolean) {
  if (telemetrySaving.value) return
  telemetrySaving.value = true
  telemetryError.value = null
  telemetryRetry.value = undefined
  telemetrySaved.value = false
  try {
    const { data, error: err, response } = await api.PUT('/api/v1/admin/telemetry', {
      body: { enabled },
    })
    if (response?.status === 403) {
      telemetryForbidden.value = true
    } else if (err) {
      telemetryError.value = formatApiError(err)
      telemetryRetry.value = () => saveTelemetry(enabled)
    } else {
      telemetryEnabled.value = data?.enabled ?? enabled
      telemetrySaved.value = true
    }
  } catch (e: unknown) {
    telemetryError.value = formatApiError(e)
    telemetryRetry.value = () => saveTelemetry(enabled)
  } finally {
    telemetrySaving.value = false
  }
}

watch(() => wizardState.pipelineDescription, () => {
  if (confirmEmptyRun.value) {
    confirmEmptyRun.value = false
    emptyRunWarning.value = null
  }
})

watch(currentStep, (step) => {
  if (step === 1 && connectors.value.length === 0 && !loadingConnectors.value) {
    void loadConnectors()
  }
  if (step === 4 && libraryItems.value.length === 0 && !loadingLibrary.value) {
    void loadLibrary()
  }
  if (step === 6 && !telemetryLoading.value) {
    void loadTelemetryStatus()
  }
})

onMounted(() => {
  void loadConnectors()
})

onBeforeUnmount(() => {
  disposeFirstRun()
})
</script>
