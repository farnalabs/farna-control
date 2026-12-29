<template>
  <FeatureGate feature-name="eval_system" show-disabled>

    <div class="page-wide">
    <PageHeader
      :title="$t('views.CheckEditorView.check_editor')"
      :subtitle="$t('views.CheckEditorView.create_and_manage_check_definitions')"
      :tabs="checkPageTabs"
    />

    <!-- Deep link (?pipeline_id=) pointing at a pipeline that no longer exists
         (deleted, or never visible to this org): the page falls back to the
         all-pipelines state instead of rendering an empty editor, and says so
         so the fallback is never mistaken for a broken link. -->
    <Notice
      v-if="pipelineLinkNotice"
      variant="warning"
      live="polite"
      role="status"
      :icon="false"
      padding="none"
      class="mb-4 px-3 py-2 text-sm"
      data-testid="check-editor-pipeline-link-notice"
    >
      {{ $t('views.CheckEditorView.pipeline_link_notice') }}
    </Notice>

    <LoadingSpinner v-if="loading" />

    <ErrorAlert v-else-if="pageError" :message="pageError" :on-retry="retryPageLoad" />

    <template v-else>
      <div class="grid gap-6 lg:grid-cols-2">
        <div>
          <label for="checkeditorview-field-8" class="mb-1.5 block text-sm font-medium">{{ $t('views.CheckEditorView.pipeline') }}</label>
          <Select
  id="checkeditorview-field-8"
  :aria-label="$t('views.CheckEditorView.pipeline_aria')"
  v-model="selectedPipelineId"
  @update:model-value="onPipelineChange"
  :placeholder="$t('views.CheckEditorView.select_a_pipeline')"
  data-testid="check-editor-pipeline"
  class="w-full"
  :options="[{ value: '__all__', label: $t('common.none') }, ...pipelines.map(p => ({ value: p.id, label: p.name }))]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
        </div>

        <div>
          <label for="checkeditorview-field-7" class="mb-1.5 block text-sm font-medium">{{ $t('views.CheckEditorView.node') }} <span class="text-muted-foreground">({{ $t('views.CheckEditorView.node_optional') }})</span></label>
          <Select
  id="checkeditorview-field-7"
  :aria-label="$t('views.CheckEditorView.node_aria')"
  v-model="form.node_id"
  :disabled="!selectedPipelineId || nodesLoading"
  :placeholder="$t('views.CheckEditorView.select_a_node')"
  data-testid="check-editor-node"
  class="w-full"
  :options="[{ value: '__all__', label: $t('views.CheckEditorView.all_pipeline_outputs') }, ...nodes.map(n => ({ value: n.id, label: n.label || n.node_type || shortId(n.id) }))]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
          <div v-if="nodesLoading" class="mt-1 text-xs text-muted-foreground">{{ $t('views.CheckEditorView.loading_nodes') }}</div>
          <ErrorAlert v-if="nodesError" :message="nodesError" :on-retry="loadNodes" compact class="mt-1" />
        </div>
      </div>

      <div class="grid gap-8 lg:grid-cols-5">
        <div class="lg:col-span-3">
          <DataCard
            :title="editingCheckId ? $t('views.CheckEditorView.edit_check') : $t('views.CheckEditorView.new_check')"
            heading-level="h2"
            padding="lg"
            elevation="sm"
          >
            <div class="space-y-4">
              <div>
                <label for="checkeditorview-field-6" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.name') }}</label>
                <Input id="checkeditorview-field-6"
                  v-model="form.name"
                  type="text"
                  data-testid="check-editor-name"
                  class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  :placeholder="$t('views.CheckEditorView.name_placeholder')"
                />
              </div>

              <!-- ADR 066 D19: a two-axis Judging control — mechanism first,
                   then the backing. Never one flat list mixing a deterministic
                   check_type with a backend. -->
              <DataCard
                :title="$t('views.CheckEditorView.judging.heading')"
                heading-level="h3"
                data-testid="check-editor-judging"
              >
                <div>
                  <label for="checkeditorview-mechanism" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.mechanism') }}</label>
                  <Select
                    id="checkeditorview-mechanism"
                    :aria-label="$t('views.CheckEditorView.judging.mechanismAria')"
                    :model-value="isTyped ? 'typed_questions' : 'deterministic'"
                    :placeholder="$t('views.CheckEditorView.judging.mechanism')"
                    data-testid="check-editor-check-type"
                    class="w-full"
                    :options="mechanismOptions"
                    option-label="label"
                    option-value="value"
                    @update:model-value="onMechanismChange"
                  >
                    <template #option="{ option }">
                      <span :data-value="option.value">{{ option.label }}</span>
                    </template>
                  </Select>
                </div>

                <template v-if="isTyped">
                  <Notice v-if="legacyMode" variant="warning" :icon="false" padding="sm" radius="sm" class="mt-3 text-xs" data-testid="check-editor-legacy-notice">
                    <p class="font-medium">{{ $t('views.CheckEditorView.judging.legacyNoticeTitle') }}</p>
                    <p class="mt-1 text-muted-foreground">{{ $t('views.CheckEditorView.judging.legacyNoticeBody') }}</p>
                    <pre class="mt-2 max-h-40 overflow-auto rounded bg-background p-2 font-mono text-[11px]">{{ legacyConfigJson }}</pre>
                    <Button
                      type="button"
                      size="sm"
                      class="mt-2"
                      data-testid="check-editor-migrate-legacy"
                      @click="migrateLegacyConfig"
                    >
                      {{ $t('views.CheckEditorView.judging.migrateLegacy') }}
                    </Button>
                  </Notice>

                  <div v-else class="mt-3 space-y-3" data-testid="check-editor-config">
                    <div>
                      <label for="checkeditorview-backing-kind" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.backing') }}</label>
                      <Select
                        id="checkeditorview-backing-kind"
                        :aria-label="$t('views.CheckEditorView.judging.backingAria')"
                        v-model="typedDraft.backingKind"
                        data-testid="check-editor-backing-kind"
                        class="w-full"
                        :options="backingOptions"
                        option-label="label"
                        option-value="value"
                      >
                        <template #option="{ option }">
                          <span :data-value="option.value">{{ option.label }}</span>
                        </template>
                      </Select>
                    </div>

                    <div v-if="typedDraft.backingKind === 'model_backend'">
                      <label for="checkeditorview-backing-model" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.modelBackend') }}</label>
                      <Select
                        id="checkeditorview-backing-model"
                        :aria-label="$t('views.CheckEditorView.judging.modelBackendAria')"
                        v-model="typedDraft.modelBackendId"
                        data-testid="check-editor-backing-model"
                        class="w-full"
                        :options="modelBackendOptions"
                        option-label="label"
                        option-value="value"
                      >
                        <template #option="{ option }">
                          <span :data-value="option.value">{{ option.label }}</span>
                        </template>
                      </Select>
                      <p v-if="modelBackendsError" class="mt-1 text-xs text-destructive">{{ modelBackendsError }}</p>
                      <p v-else-if="modelBackends.length === 0" class="mt-1 text-xs text-muted-foreground">{{ $t('views.CheckEditorView.judging.noModelBackends') }}</p>
                      <p v-else-if="!typedDraft.modelBackendId" class="mt-1 text-xs text-muted-foreground">{{ $t('views.CheckEditorView.judging.noBackendSelectedHint') }}</p>
                    </div>

                    <div v-else>
                      <label for="checkeditorview-backing-vendor" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.decisionVendor') }}</label>
                      <Input
                        id="checkeditorview-backing-vendor"
                        v-model="typedDraft.decisionVendor"
                        type="text"
                        data-testid="check-editor-backing-vendor"
                        class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        :placeholder="$t('views.CheckEditorView.judging.decisionVendorPlaceholder')"
                      />
                      <label for="checkeditorview-backing-model-class" class="mb-1 mt-2 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.decisionModelClass') }}</label>
                      <Input
                        id="checkeditorview-backing-model-class"
                        v-model="typedDraft.decisionModelClass"
                        type="text"
                        data-testid="check-editor-backing-model-class"
                        class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        :placeholder="$t('views.CheckEditorView.judging.decisionModelClassPlaceholder')"
                      />
                    </div>

                    <p class="rounded bg-muted px-2 py-1 text-xs text-muted-foreground" data-testid="check-editor-backing-preview">
                      {{ backingPreview }}
                    </p>

                    <div>
                      <label for="checkeditorview-verdict-kind" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.verdictKind') }}</label>
                      <Select
                        id="checkeditorview-verdict-kind"
                        :aria-label="$t('views.CheckEditorView.judging.verdictKindAria')"
                        v-model="typedDraft.verdictKind"
                        data-testid="check-editor-verdict-kind"
                        class="w-full"
                        :options="verdictKindOptions"
                        option-label="label"
                        option-value="value"
                      >
                        <template #option="{ option }">
                          <span :data-value="option.value">{{ option.label }}</span>
                        </template>
                      </Select>
                    </div>
                    <Notice
                      v-if="typedDraft.verdictKind === 'derivation'"
                      variant="danger"
                      :icon="false"
                      padding="xs"
                      radius="sm"
                      live="assertive"
                      data-testid="check-editor-derivation-warning"
                      class="text-xs"
                    >
                      {{ $t('views.CheckEditorView.judging.derivationWarning') }}
                    </Notice>

                    <div>
                      <label for="checkeditorview-field" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.judgedField') }}</label>
                      <Input
                        id="checkeditorview-field"
                        v-model="typedDraft.field"
                        type="text"
                        data-testid="check-editor-field"
                        :disabled="typedDraft.judgeWholeOutput"
                        class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
                        :placeholder="$t('views.CheckEditorView.judging.judgedFieldPlaceholder')"
                      />
                      <Checkbox
                        v-model="typedDraft.judgeWholeOutput"
                        class="mt-2 flex items-center gap-2 text-xs"
                        control-class="accent-primary"
                        data-testid="check-editor-judge-whole-output"
                      >
                        <span>{{ $t('views.CheckEditorView.judging.judgeWholeOutput') }}</span>
                      </Checkbox>
                    </div>

                    <div>
                      <label for="checkeditorview-context-fields" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.contextFields') }}</label>
                      <Input
                        id="checkeditorview-context-fields"
                        v-model="typedDraft.contextFields"
                        type="text"
                        data-testid="check-editor-context-fields"
                        class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        :placeholder="$t('views.CheckEditorView.judging.contextFieldsPlaceholder')"
                      />
                    </div>

                    <div class="rounded border border-dashed p-3">
                      <div class="mb-2 flex items-center justify-between gap-2">
                        <h4 class="text-xs font-semibold uppercase tracking-wide">{{ $t('views.CheckEditorView.judging.questions') }}</h4>
                        <Button
                          type="button"
                          variant="secondary"
                          size="sm"
                          data-testid="check-editor-question-add"
                          @click="addQuestion"
                        >
                          {{ $t('views.CheckEditorView.judging.addQuestion') }}
                        </Button>
                      </div>

                      <div
                        v-for="(question, questionIndex) in typedDraft.questions"
                        :key="questionIndex"
                        data-testid="check-editor-question"
                        class="mb-3 space-y-2 rounded border bg-background p-3 last:mb-0"
                      >
                        <div class="flex items-center justify-between gap-2">
                          <span class="text-xs font-medium">{{ $t('views.CheckEditorView.judging.questionNumber', { index: questionIndex + 1 }) }}</span>
                          <Button
                            type="button"
                            variant="danger-text"
                            size="xs"
                            data-testid="check-editor-question-remove"
                            :aria-label="$t('views.CheckEditorView.judging.removeQuestionAria', { index: questionIndex + 1 })"
                            @click="removeQuestion(questionIndex)"
                          >
                            <template #icon><Trash2 class="h-3.5 w-3.5" aria-hidden="true" /></template>
                          </Button>
                        </div>

                        <div class="grid gap-2 sm:grid-cols-2">
                          <div>
                            <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.questionId') }}</span>
                            <Input
                              v-model="question.id"
                              type="text"
                              data-testid="check-editor-question-id"
                              :aria-label="$t('views.CheckEditorView.judging.questionIdAria', { index: questionIndex + 1 })"
                              class="w-full rounded-lg border border-input bg-background px-2 py-1.5 font-mono text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            />
                          </div>
                          <div>
                            <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.questionType') }}</span>
                            <Select
                              :aria-label="$t('views.CheckEditorView.judging.questionTypeAria', { index: questionIndex + 1 })"
                              :model-value="question.type"
                              data-testid="check-editor-question-type"
                              class="w-full"
                              :options="questionTypeOptions"
                              option-label="label"
                              option-value="value"
                              @update:model-value="(value) => setQuestionType(question, value)"
                            >
                              <template #option="{ option }">
                                <span :data-value="option.value">{{ option.label }}</span>
                              </template>
                            </Select>
                          </div>
                        </div>

                        <div>
                          <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.instructions') }}</span>
                          <textarea
                            v-model="question.instructions"
                            rows="2"
                            data-testid="check-editor-question-instructions"
                            :aria-label="$t('views.CheckEditorView.judging.instructionsAria', { index: questionIndex + 1 })"
                            class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          />
                        </div>

                        <div>
                          <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.criteria') }}</span>
                          <textarea
                            v-model="question.criteriaText"
                            rows="2"
                            data-testid="check-editor-question-criteria"
                            :aria-label="$t('views.CheckEditorView.judging.criteriaAria', { index: questionIndex + 1 })"
                            :placeholder="$t('views.CheckEditorView.judging.criteriaPlaceholder')"
                            class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          />
                        </div>

                        <div class="grid gap-2 sm:grid-cols-3">
                          <div>
                            <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.weight') }}</span>
                            <Input
                              v-model="question.weight"
                              type="number"
                              min="0"
                              step="0.1"
                              data-testid="check-editor-question-weight"
                              :aria-label="$t('views.CheckEditorView.judging.weightAria', { index: questionIndex + 1 })"
                              class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            />
                          </div>
                          <div>
                            <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.minPassConfidence') }}</span>
                            <Input
                              v-model="question.minPassConfidence"
                              type="number"
                              min="0"
                              max="1"
                              step="0.05"
                              data-testid="check-editor-question-min-confidence"
                              :aria-label="$t('views.CheckEditorView.judging.minPassConfidenceAria', { index: questionIndex + 1 })"
                              class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            />
                          </div>
                          <Checkbox
                            v-model="question.required"
                            class="flex items-end gap-2 pb-1 text-xs"
                            control-class="accent-primary"
                            data-testid="check-editor-question-required"
                            :aria-label="$t('views.CheckEditorView.judging.requiredAria', { index: questionIndex + 1 })"
                          >
                            <span>{{ $t('views.CheckEditorView.judging.required') }}</span>
                          </Checkbox>
                        </div>

                        <div v-if="question.type === 'choice'" class="rounded border border-dashed p-2">
                          <div class="mb-2 flex items-center justify-between gap-2">
                            <span class="text-xs font-medium">{{ $t('views.CheckEditorView.judging.options') }}</span>
                            <Button
                              type="button"
                              variant="secondary"
                              size="sm"
                              data-testid="check-editor-question-add-option"
                              :disabled="question.options.length >= maxChoiceOptions"
                              @click="addOption(question)"
                            >
                              {{ $t('views.CheckEditorView.judging.addOption') }}
                            </Button>
                          </div>
                          <div
                            v-for="(option, optionIndex) in question.options"
                            :key="optionIndex"
                            class="mb-2 grid gap-2 sm:grid-cols-12"
                          >
                            <Input
                              v-model="option.key"
                              type="text"
                              data-testid="check-editor-question-option-key"
                              :aria-label="$t('views.CheckEditorView.judging.optionKeyAria', { question: questionIndex + 1, option: optionIndex + 1 })"
                              :placeholder="$t('views.CheckEditorView.judging.optionKey')"
                              class="rounded-lg border border-input bg-background px-2 py-1.5 font-mono text-xs sm:col-span-3"
                            />
                            <Input
                              v-model="option.description"
                              type="text"
                              data-testid="check-editor-question-option-description"
                              :aria-label="$t('views.CheckEditorView.judging.optionDescriptionAria', { question: questionIndex + 1, option: optionIndex + 1 })"
                              :placeholder="$t('views.CheckEditorView.judging.optionDescription')"
                              class="rounded-lg border border-input bg-background px-2 py-1.5 text-xs sm:col-span-4"
                            />
                            <Checkbox
                              v-model="option.passing"
                              class="flex items-center gap-1 text-xs sm:col-span-2"
                              control-class="accent-primary"
                              data-testid="check-editor-question-option-passing"
                              :aria-label="$t('views.CheckEditorView.judging.optionPassingAria', { question: questionIndex + 1, option: optionIndex + 1 })"
                            >
                              <span>{{ $t('views.CheckEditorView.judging.passing') }}</span>
                            </Checkbox>
                            <Input
                              v-model="option.score"
                              type="number"
                              min="0"
                              max="1"
                              step="0.05"
                              data-testid="check-editor-question-option-score"
                              :aria-label="$t('views.CheckEditorView.judging.optionScoreAria', { question: questionIndex + 1, option: optionIndex + 1 })"
                              :placeholder="$t('views.CheckEditorView.judging.optionScore')"
                              class="rounded-lg border border-input bg-background px-2 py-1.5 text-xs sm:col-span-2"
                            />
                            <Button
                              type="button"
                              variant="danger-text"
                              size="xs"
                              class="sm:col-span-1"
                              data-testid="check-editor-question-remove-option"
                              :aria-label="$t('views.CheckEditorView.judging.removeOptionAria', { question: questionIndex + 1, option: optionIndex + 1 })"
                              @click="removeOption(question, optionIndex)"
                            >
                              <template #icon><Trash2 class="h-3.5 w-3.5" aria-hidden="true" /></template>
                            </Button>
                          </div>
                          <p class="text-[11px] text-muted-foreground">{{ $t('views.CheckEditorView.judging.optionsHint') }}</p>
                        </div>

                        <div v-if="question.type === 'score'" class="rounded border border-dashed p-2">
                          <div class="mb-2 flex items-center justify-between gap-2">
                            <span class="text-xs font-medium">{{ $t('views.CheckEditorView.judging.levels') }}</span>
                            <Button
                              type="button"
                              variant="secondary"
                              size="sm"
                              data-testid="check-editor-question-add-level"
                              :disabled="question.levels.length >= maxScoreLevels"
                              @click="addLevel(question)"
                            >
                              {{ $t('views.CheckEditorView.judging.addLevel') }}
                            </Button>
                          </div>
                          <div
                            v-for="(level, levelIndex) in question.levels"
                            :key="levelIndex"
                            class="mb-2 grid gap-2 sm:grid-cols-12"
                          >
                            <Input
                              v-model="level.score"
                              type="number"
                              data-testid="check-editor-question-level-score"
                              :aria-label="$t('views.CheckEditorView.judging.levelScoreAria', { question: questionIndex + 1, level: levelIndex + 1 })"
                              :placeholder="$t('views.CheckEditorView.judging.levelScore')"
                              class="rounded-lg border border-input bg-background px-2 py-1.5 text-xs sm:col-span-3"
                            />
                            <Input
                              v-model="level.description"
                              type="text"
                              data-testid="check-editor-question-level-description"
                              :aria-label="$t('views.CheckEditorView.judging.levelDescriptionAria', { question: questionIndex + 1, level: levelIndex + 1 })"
                              :placeholder="$t('views.CheckEditorView.judging.levelDescription')"
                              class="rounded-lg border border-input bg-background px-2 py-1.5 text-xs sm:col-span-8"
                            />
                            <Button
                              type="button"
                              variant="danger-text"
                              size="xs"
                              class="sm:col-span-1"
                              data-testid="check-editor-question-remove-level"
                              :aria-label="$t('views.CheckEditorView.judging.removeLevelAria', { question: questionIndex + 1, level: levelIndex + 1 })"
                              @click="removeLevel(question, levelIndex)"
                            >
                              <template #icon><Trash2 class="h-3.5 w-3.5" aria-hidden="true" /></template>
                            </Button>
                          </div>
                          <div class="grid gap-2 sm:grid-cols-2">
                            <div>
                              <span class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.passFrom') }}</span>
                              <Input
                                v-model="question.passFrom"
                                type="number"
                                data-testid="check-editor-question-pass-from"
                                :aria-label="$t('views.CheckEditorView.judging.passFromAria', { index: questionIndex + 1 })"
                                class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs"
                              />
                            </div>
                          </div>
                          <p class="mt-1 text-[11px] text-muted-foreground">{{ $t('views.CheckEditorView.judging.levelsHint') }}</p>
                        </div>
                      </div>
                    </div>

                    <div class="grid gap-2 sm:grid-cols-3">
                      <div>
                        <label for="checkeditorview-pass-rule" class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.passRuleThreshold') }}</label>
                        <Input
                          id="checkeditorview-pass-rule"
                          v-model="typedDraft.threshold"
                          type="number"
                          min="0"
                          max="1"
                          step="0.05"
                          data-testid="check-editor-pass-rule-threshold"
                          class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        />
                      </div>
                      <div>
                        <label for="checkeditorview-timeout-question" class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.perQuestionSeconds') }}</label>
                        <Input
                          id="checkeditorview-timeout-question"
                          v-model="typedDraft.perQuestionSeconds"
                          type="number"
                          min="0"
                          step="1"
                          data-testid="check-editor-timeout-question"
                          class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        />
                      </div>
                      <div>
                        <label for="checkeditorview-timeout-definition" class="mb-1 block text-xs font-medium">{{ $t('views.CheckEditorView.judging.perDefinitionSeconds') }}</label>
                        <Input
                          id="checkeditorview-timeout-definition"
                          v-model="typedDraft.perDefinitionSeconds"
                          type="number"
                          min="0"
                          step="1"
                          data-testid="check-editor-timeout-definition"
                          class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        />
                      </div>
                    </div>
                  </div>

                  <Notice
                    v-if="!legacyMode && clientErrors.length > 0"
                    variant="danger"
                    :icon="false"
                    padding="xs"
                    radius="sm"
                    live="polite"
                    data-testid="check-editor-client-errors"
                    class="mt-3 text-xs"
                  >
                    <ul class="list-disc space-y-0.5 pl-4">
                      <li v-for="(error, errorIndex) in clientErrors" :key="`${error.path}-${errorIndex}`">
                        {{ $t('views.CheckEditorView.judging.errors.' + error.key, error.params ?? {}) }}
                      </li>
                    </ul>
                  </Notice>
                </template>

                <template v-else>
                  <div class="mt-3">
                    <label for="checkeditorview-deterministic-type" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.deterministicType') }}</label>
                    <Select
                      id="checkeditorview-deterministic-type"
                      :aria-label="$t('views.CheckEditorView.judging.deterministicTypeAria')"
                      :model-value="deterministicType"
                      data-testid="check-editor-deterministic-type"
                      class="w-full"
                      :options="deterministicOptions"
                      option-label="label"
                      option-value="value"
                      @update:model-value="onDeterministicTypeChange"
                    >
                      <template #option="{ option }">
                        <span :data-value="option.value">{{ option.label }}</span>
                      </template>
                    </Select>
                  </div>

                  <div class="mt-3">
                    <label for="checkeditorview-field-4" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.config_json') }} <span class="text-muted-foreground">{{ $t('views.CheckEditorView.config_json_hint') }}</span></label>
                    <textarea id="checkeditorview-field-4"
                      v-model="form.config_json"
                      rows="6"
                      data-testid="check-editor-config"
                      class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      :placeholder="configPlaceholder"
                    />
                    <div v-if="configParseError" class="mt-1 text-xs text-destructive">{{ configParseError }}</div>
                  </div>
                </template>

                <Notice
                  v-if="serverConfigError"
                  variant="danger"
                  :icon="false"
                  padding="xs"
                  radius="sm"
                  live="assertive"
                  data-testid="check-editor-server-error"
                  class="mt-3 text-xs"
                >
                  <p class="font-medium">{{ serverConfigErrorHeading }}</p>
                  <p class="mt-1">{{ serverConfigError.message }}</p>
                </Notice>
              </DataCard>

              <div>
                <label for="checkeditorview-field-3" class="mb-1 block text-sm font-medium">
                  {{ $t('views.CheckEditorView.pass_threshold') }}
                  <span class="text-muted-foreground">({{ form.pass_threshold.toFixed(2) }})</span>
                </label>
                <div class="flex items-center gap-3">
                  <span class="text-xs text-muted-foreground">0.0</span>
                  <input id="checkeditorview-field-3"
                    v-model.number="form.pass_threshold"
                    type="range"
                    min="0"
                    max="1"
                    step="0.05"
                    data-testid="check-editor-pass-threshold"
                    class="h-2 w-full cursor-pointer appearance-none rounded-full bg-input accent-primary"
                    :aria-label="$t('views.CheckEditorView.pass_threshold_aria')"
                  />
                  <span class="text-xs text-muted-foreground">1.0</span>
                </div>
                <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.CheckEditorView.pass_threshold_hint') }}</p>
              </div>

              <!-- Policy Gate section -->
              <div class="rounded-lg border border-dashed border-primary/30 bg-primary/5 p-4">
                <h3 class="mb-3 text-sm font-semibold" data-testid="policy-gate-heading">{{ $t('views.CheckEditorView.policyGate.heading') }}</h3>

                <div class="space-y-3">
                  <div class="flex items-center gap-4">
                    <label class="flex items-center gap-2 text-sm">
                      <input
                        type="radio"
                        value="warn"
                        v-model="policyGate.action"
                        data-testid="policy-gate-action-warn"
                        class="accent-primary"
                      />
                      <span>{{ $t('views.CheckEditorView.policyGate.actionWarnLabel') }}</span>
                    </label>
                    <label class="flex items-center gap-2 text-sm">
                      <input
                        type="radio"
                        value="escalate"
                        v-model="policyGate.action"
                        data-testid="policy-gate-action-escalate"
                        class="accent-primary"
                      />
                      <span>{{ $t('views.CheckEditorView.policyGate.actionEscalateLabel') }}</span>
                    </label>
                    <label class="flex items-center gap-2 text-sm">
                      <input
                        type="radio"
                        value="block"
                        v-model="policyGate.action"
                        data-testid="policy-gate-action-block"
                        class="accent-primary"
                      />
                      <span>{{ $t('views.CheckEditorView.policyGate.actionBlockLabel') }}</span>
                    </label>
                  </div>

                   <p class="text-xs text-muted-foreground">
                     {{ $t(`views.CheckEditorView.policyGate.${policyGateDescriptionKey}`) }}
                   </p>
                   <div v-if="isGateWeakening" class="space-y-1">
                     <label for="policy-gate-reason" class="mb-1 block text-xs font-medium">{{ $t('common.reason') }}</label>
                     <Input
                       id="policy-gate-reason"
                       v-model="policyGate.reason"
                       type="text"
                       required
                       data-testid="policy-gate-reason"
                       class="w-full rounded-lg border border-input bg-background px-2 py-1.5 text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                       :placeholder="policyGate.action === 'escalate'
                         ? $t('views.CheckEditorView.policyGate.weakenReasonEscalatePlaceholder')
                         : $t('views.CheckEditorView.policyGate.weakenReasonPlaceholder')"
                     />
                   </div>

                  <!-- Operator enable/disable toggle (CO-5) -->
                  <div v-if="policyGate.exists" class="flex items-center gap-2">
                    <ToggleSwitch
                      :checked="policyGate.enabled"
                      :label="$t('views.CheckEditorView.policyGate.toggleAriaLabel')"
                      :disabled="gateToggleBusy"
                      :toggling="gateToggleBusy"
                      data-testid="policy-gate-toggle"
                      @toggle="requestToggleGate"
                    />
                    <span class="text-xs text-muted-foreground">
                      {{ policyGate.enabled
                        ? $t('views.CheckEditorView.policyGate.enabledDescription')
                        : $t('views.CheckEditorView.policyGate.disabledDescription')
                      }}
                    </span>
                  </div>

                  <!-- Toggle disable confirmation (mirrors delete-confirmation pattern) -->
                  <dialog
                    v-if="gateToggleConfirming"
                    open
                    :aria-label="$t('views.CheckEditorView.policyGate.toggleDisableConfirm')"
                    data-testid="policy-gate-toggle-confirm-dialog"
                    class="static m-0 w-full border-0 bg-transparent p-0"
                    @keydown="onGateToggleDialogKeydown"
                  >
                    <Notice
                      variant="danger"
                      :icon="false"
                      padding="xs"
                      radius="sm"
                      class="flex w-full items-center gap-2 text-xs"
                    >
                      <span>
                        {{ $t('views.CheckEditorView.policyGate.toggleDisableConfirm') }}
                        <template v-if="policyGate.action === 'block'">
                          {{ $t('views.CheckEditorView.policyGate.toggleDisableBlockWarning') }}
                        </template>
                        <template v-else-if="policyGate.action === 'escalate'">
                          {{ $t('views.CheckEditorView.policyGate.toggleDisableEscalateWarning') }}
                        </template>
                      </span>
                      <Button
                        type="button"
                        variant="danger"
                        size="xs"
                        data-testid="policy-gate-confirm-toggle-disable"
                        ref="gateToggleConfirmBtnRef"
                        @click="confirmToggleGate"
                      >
                        {{ $t('views.CheckEditorView.policyGate.toggleConfirmDisable') }}
                      </Button>
                      <Button
                        type="button"
                        variant="plain"
                        size="xs"
                        data-testid="policy-gate-cancel-toggle-disable"
                        @click="cancelToggleGate"
                      >
                        {{ $t('common.no') }}
                      </Button>
                    </Notice>
                  </dialog>

                  <!-- Delete gate button -->
                  <div v-if="policyGate.exists" class="flex items-center gap-2">
                    <template v-if="!gateDeleteConfirming">
                      <Button
                        type="button"
                        variant="danger"
                        outlined
                        size="xs"
                        data-testid="policy-gate-delete"
                        ref="gateDeleteBtnRef"
                        :aria-label="$t('views.CheckEditorView.policyGate.deleteAriaLabel')"
                        @click="gateDeleteConfirming = true"
                      >
                        <template #icon><Trash2 class="h-3 w-3" aria-hidden="true" /></template>
                      </Button>
                    </template>
                    <template v-else>
                      <dialog
                        open
                        :aria-label="$t('views.CheckEditorView.policyGate.deleteConfirm')"
                        data-testid="policy-gate-confirm-dialog"
                        class="static m-0 w-full border-0 bg-transparent p-0"
                        @keydown="onGateDialogKeydown"
                      >
                        <Notice
                          variant="danger"
                          :icon="false"
                          padding="xs"
                          radius="sm"
                          class="flex w-full items-center gap-2 text-xs"
                        >
                          <span>
                            {{ $t('views.CheckEditorView.policyGate.deleteConfirm') }}
                            <template v-if="policyGate.action === 'block'">
                              {{ $t('views.CheckEditorView.policyGate.deleteConfirmBlockWarning') }}
                            </template>
                            <template v-else-if="policyGate.action === 'escalate'">
                              {{ $t('views.CheckEditorView.policyGate.deleteConfirmEscalateWarning') }}
                            </template>
                          </span>
                          <Button
                            type="button"
                            variant="danger"
                            size="xs"
                            data-testid="policy-gate-confirm-delete"
                            ref="gateDeleteConfirmBtnRef"
                            @click="deletePolicyGate"
                          >
                            {{ $t('common.confirm') }}
                          </Button>
                          <Button
                            type="button"
                            variant="plain"
                            size="xs"
                            data-testid="policy-gate-cancel-delete"
                            @click="cancelGateDelete"
                          >
                            {{ $t('common.no') }}
                          </Button>
                        </Notice>
                      </dialog>
                    </template>
                  </div>

                  <!-- Gate error state -->
                  <ErrorAlert
                    v-if="gateError"
                    compact
                    data-testid="policy-gate-error"
                  >
                    <span>{{ $t('views.CheckEditorView.policyGate.errorState') }}</span>
                    <template #actions>
                      <button
                        type="button"
                        data-testid="policy-gate-retry"
                        :aria-label="$t('views.CheckEditorView.policyGate.retryAriaLabel')"
                        class="rounded bg-destructive/10 px-2 py-0.5 text-xs font-medium text-destructive-text hover:bg-destructive/20"
                        @click="retryPolicyGate"
                      >
                        {{ $t('views.CheckEditorView.policyGate.retry') }}
                      </button>
                    </template>
                  </ErrorAlert>
                </div>
              </div>

              <!-- Dirty-gate confirm dialog -->
              <dialog
                v-if="dirtyConfirmVisible"
                open
                :aria-label="$t('views.CheckEditorView.policyGate.dirtyConfirmAriaLabel')"
                data-testid="dirty-confirm-dialog"
                class="static m-0 w-full border-0 bg-transparent p-0"
                @keydown="onDirtyDialogKeydown"
              >
                <Notice
                  variant="danger"
                  :icon="false"
                  padding="xs"
                  radius="sm"
                  class="flex w-full items-center gap-2 text-xs"
                >
                  <span>{{ $t('views.CheckEditorView.policyGate.unsavedChangesConfirm') }}</span>
                  <Button
                    type="button"
                    data-testid="dirty-confirm-proceed"
                    variant="danger"
                    size="xs"
                    @click="resolveDirtyConfirm(true)"
                    ref="dirtyConfirmProceedBtnRef"
                  >
                    {{ $t('views.CheckEditorView.policyGate.dirtyConfirmProceed') }}
                  </Button>
                  <Button
                    type="button"
                    data-testid="dirty-confirm-stay"
                    variant="plain"
                    size="xs"
                    @click="resolveDirtyConfirm(false)"
                  >
                    {{ $t('views.CheckEditorView.policyGate.dirtyConfirmStay') }}
                  </Button>
                </Notice>
              </dialog>

              <div class="flex items-center gap-2 pt-2">
              <Button :disabled="!canSave || saving" data-testid="check-editor-save" @click="saveCheck">
                {{ saving ? $t('common.saving') : editingCheckId ? $t('views.CheckEditorView.update') : $t('common.save') }}
              </Button>
                <Button
                  type="button"
                  v-if="editingCheckId"
                  variant="secondary"
                  data-testid="check-editor-cancel"
                  @click="handleCancel"
                >
                  {{ $t('common.cancel') }}
                </Button>
              </div>

              <div v-if="formError" class="text-sm text-destructive">{{ formError }}</div>
              <div v-if="formSuccess" class="text-sm text-success-text">{{ formSuccess }}</div>
            </div>
          </DataCard>
        </div>

        <CheckList
          :checks="checks"
          :checks-error="checksError"
          :checks-loading="checksLoading"
          :selected-pipeline-id="selectedPipelineId"
          :check-gate-actions="checkGateActions"
          :can-delete-check="canDeleteCheck"
          :deleting-check-id="deletingCheckId"
          :deleting="deleting"
          @edit="startEdit"
          @confirm-delete="confirmDelete"
          @delete="deleteCheck"
          @cancel-delete="deletingCheckId = null"
          @retry="loadChecks"
        />
      </div>
    </template>
  </div>
  </FeatureGate>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter, type LocationQueryRaw } from 'vue-router'
import { useDataFetch } from '../composables/useDataFetch'
import { useCheckPolicyGate } from '../composables/useCheckPolicyGate'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import { shortId } from '../utils/format'
import { formatApiError } from '../lib/api/formatError'
import { useProductAnalytics } from '../composables/useProductAnalytics'
import { ANALYTICS_EVENTS } from '../composables/productAnalyticsEvents'
import DataCard from '../components/ui/DataCard.vue'
import { usePlanStore } from '../stores/planStore'
import { useCurrentUser } from '../composables/useCurrentUser'
import FeatureGate from '../components/FeatureGate.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import ToggleSwitch from '../components/shared/ToggleSwitch.vue'
import Button from '../components/ui/Button.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import Input from '../components/ui/Input.vue'
import Select from '../components/shared/AppSelect.vue'
import CheckList from '../components/check/CheckList.vue'
import { Trash2 } from '@lucide/vue'
import { api } from '../lib/api/client'
import {
  MAX_CHOICE_OPTIONS,
  MAX_SCORE_LEVELS,
  buildTypedJudgeConfig,
  createDefaultDraft,
  createQuestion,
  draftFromConfig,
  seedAnswerSpace,
  validateTypedJudgeDraft,
  type QuestionDraft,
  type QuestionType,
  type TypedJudgeDraft,
} from '../components/check/typedJudge'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()

// Set when a `?pipeline_id=` deep link does not resolve to a visible pipeline.
const pipelineLinkNotice = ref(false)

// Route-per-tab navigation across the check surface (costs-style), so the list,
// the editor and the proposals queue are three destinations, not query states.
const checkPageTabs = computed(() => [
  { label: t('views.ChecksListView.tabs_all'), to: '/checks' },
  { label: t('views.ChecksListView.tabs_editor'), to: '/checks/editor' },
  { label: t('views.ChecksListView.tabs_proposals'), to: '/checks/proposals' },
])

const planStore = usePlanStore()
const { orgRole, jwtPayload } = useCurrentUser()
const { track } = useProductAnalytics()

// FAR-2620: `DELETE /api/v1/checks/{check_id}` enforces TWO gates — the route
// permission `check.definition.delete` (operator floor, resolved live by the
// server into `planStore.userPermissions`) AND an in-body
// `principal.org_role != "admin"` rejection. The editor route only requires
// create/update (operator), so an operator reaches this page; the delete
// affordance must mirror the endpoint's real condition, not the editor's, or
// it offers an action that answers 403.
//
// Both halves are load-bearing: a scoped API key can hold the permission
// without the admin org role, and a system admin can resolve admin-floor
// permissions while carrying a non-admin org role — the endpoint refuses both,
// so the client gate must too. Either half missing or unresolved (fail closed)
// hides the action.
const CHECK_DEFINITION_DELETE_PERMISSION = 'check.definition.delete'
const canDeleteCheck = computed(
  () =>
    orgRole.value === 'admin' &&
    planStore.userPermissions.includes(CHECK_DEFINITION_DELETE_PERMISSION),
)

interface PipelineItem {
  id: string
  name: string
  description: string | null
}

interface GraphNode {
  id: string
  node_type: string
  label?: string | null
  agent_id?: string | null
  position: { x: number; y: number }
}

interface CheckJudgeDisplay {
  display?: string
}

interface CheckDefinition {
  id: string
  pipeline_id: string
  node_id: string | null
  name: string
  check_type: string
  config_json: Record<string, unknown>
  pass_threshold?: number | null
  suite_id?: string | null
  created_by: string
  judge?: CheckJudgeDisplay | null
}

interface ModelBackendItem {
  id: string
  name: string
  display_name: string
  provider: string
  model_id: string
}

type DeterministicType = 'regex' | 'json_schema' | 'custom_function'

const DETERMINISTIC_TYPE_OPTIONS: DeterministicType[] = ['regex', 'json_schema', 'custom_function']
const DETERMINISTIC_TYPES = new Set<DeterministicType>(DETERMINISTIC_TYPE_OPTIONS)

// A deterministic config is still authored as JSON, so each type gets a valid
// starting document instead of a placeholder the user must retype.
const DETERMINISTIC_DEFAULTS: Record<DeterministicType, string> = {
  regex: JSON.stringify({ pattern: '(error|failed)', field: 'output' }, null, 2),
  json_schema: JSON.stringify(
    { schema: { type: 'object', properties: { valid: { type: 'boolean' } } } },
    null,
    2,
  ),
  custom_function: JSON.stringify(
    { function: 'set_relation', function_config: { left_field: 'expected', right_field: 'actual', relation: 'subset' } },
    null,
    2,
  ),
}

// Stable 422 codes the judge write chokepoint emits (ADR 066 D4/D8).
const JUDGE_WRITE_CODES = new Set([
  'judge_config_invalid',
  'judge_config_typed_required',
  'judge_config_legacy_read_only',
  'judge_verdict_kind_unsupported',
  'judge_backend_not_found',
  'judge_backend_not_org_owned',
  'judge_backend_not_active',
])

const selectedPipelineId = ref('__all__')
const nodes = ref<GraphNode[]>([])
const nodesLoading = ref(false)

const nodesError = ref<string | null>(null)
const checksError = ref<string | null>(null)

const form = reactive({
  name: '',
  node_id: '__all__',
  check_type: 'model_judge',
  config_json: '',
  pass_threshold: 0.8,
})

// Typed-question authoring state (ADR 066 D4/D19). The builder owns the
// config; `form.config_json` is only the deterministic JSON editor's buffer.
const typedDraft = ref<TypedJudgeDraft>(createDefaultDraft())
const deterministicType = ref<DeterministicType>('regex')
// Authored deterministic JSON is kept per type so switching mechanism or type
// is a pause, not a silent discard (STATE-4).
const deterministicDrafts = ref<Record<DeterministicType, string>>({
  ...DETERMINISTIC_DEFAULTS,
})
// A legacy model_judge config is read-only until the author explicitly
// migrates it (ADR 066 D8) — a metadata edit must never silently rewrite it.
const legacyMode = ref(false)
const legacyConfigJson = ref<string | null>(null)
const serverConfigError = ref<{ code: string; message: string } | null>(null)
const modelBackends = ref<ModelBackendItem[]>([])
const modelBackendsError = ref<string | null>(null)

const saving = ref(false)
const formError = ref<string | null>(null)
const formSuccess = ref<string | null>(null)

const editingCheckId = ref<string | null>(null)

const checks = ref<CheckDefinition[]>([])
const checksLoading = ref(false)

const deletingCheckId = ref<string | null>(null)
const deleting = ref(false)

/**
 * The shared Button exposes its element and a `focus()`, so a confirm control
 * that used to hold a raw `<button>` ref keeps the same focus wiring.
 */
type ButtonInstance = InstanceType<typeof Button>

// Template refs are view-level bindings (a `<script setup>` template ref binds
// to them); the gate composable's auto-focus watchers drive these.
const gateDeleteBtnRef = ref<ButtonInstance | null>(null)
const gateDeleteConfirmBtnRef = ref<ButtonInstance | null>(null)
const gateToggleConfirmBtnRef = ref<ButtonInstance | null>(null)
const dirtyConfirmProceedBtnRef = ref<ButtonInstance | null>(null)

// Policy Gate state, the two-phase save's gate half, the confirm strips, the
// operator toggle, the retry path and the list badges (§3.2/§3.3/§6.1, CO-5).
const {
  isGateWeakening,
  policyGate,
  gateError,
  gatePendingCheckId,
  gateDeleteConfirming,
  checkGateActions,
  gateToggleBusy,
  gateToggleConfirming,
  dirtyConfirmVisible,
  loadGateBadges,
  fetchPolicyGate,
  persistPolicyGateIfModified,
  deletePolicyGate,
  cancelGateDelete,
  onGateDialogKeydown,
  requestToggleGate,
  onGateToggleDialogKeydown,
  doToggleGate,
  confirmGateDirty,
  resolveDirtyConfirm,
  onDirtyDialogKeydown,
  confirmToggleGate,
  cancelToggleGate,
  retryPolicyGate,
  resetGateState,
} = useCheckPolicyGate({
  checks,
  editingCheckId,
  formError,
  gateDeleteBtnRef,
  gateDeleteConfirmBtnRef,
  gateToggleConfirmBtnRef,
  dirtyConfirmProceedBtnRef,
})

// The toggle half is driven directly by the component instance in the
// policy-gate spec (F9), so `doToggleGate` is exposed for it.
defineExpose({ doToggleGate })

const policyGateDescriptionKey = computed(() => {
  if (policyGate.action === 'block') return 'actionBlockDescription'
  if (policyGate.action === 'escalate') return 'actionEscalateDescription'
  return 'actionWarnDescription'
})

const isTyped = computed(() => form.check_type === 'model_judge')

const mechanismOptions = computed(() => [
  { value: 'typed_questions', label: t('views.CheckEditorView.judging.mechanismTyped') },
  { value: 'deterministic', label: t('views.CheckEditorView.judging.mechanismDeterministic') },
])

const deterministicOptions = computed(() =>
  DETERMINISTIC_TYPE_OPTIONS.map((value) => ({
    value,
    label: t(`views.CheckEditorView.${value}`),
  })),
)

const backingOptions = computed(() => [
  { value: 'model_backend', label: t('views.CheckEditorView.judging.backingModelBackend') },
  { value: 'decision_model', label: t('views.CheckEditorView.judging.backingDecisionModel') },
])

const verdictKindOptions = computed(() => [
  { value: 'assessment', label: t('views.CheckEditorView.judging.verdictAssessment') },
  { value: 'derivation', label: t('views.CheckEditorView.judging.verdictDerivation') },
])

const questionTypeOptions = computed(() => [
  { value: 'noul', label: t('views.CheckEditorView.judging.questionTypeNoul') },
  { value: 'choice', label: t('views.CheckEditorView.judging.questionTypeChoice') },
  { value: 'score', label: t('views.CheckEditorView.judging.questionTypeScore') },
])

const modelBackendOptions = computed(() => [
  { value: '', label: t('views.CheckEditorView.judging.noBackendSelected') },
  ...modelBackends.value.map((backend) => ({
    value: backend.id,
    label: `${backend.display_name ?? backend.name} — ${backend.provider} · ${backend.model_id}`,
  })),
])

const selectedModelBackend = computed(
  () => modelBackends.value.find((backend) => backend.id === typedDraft.value.modelBackendId) ?? null,
)

// ADR 066 §0: the mechanism label is "Typed questions" and a backing renders
// as `<mechanism> — <vendor/model> (<evidence>)`. The decision-model class
// phrase is read from its one locale value; this component never composes it,
// and a model-backed judge is always labelled "LLM, self-reported confidence".
const backingPreview = computed(() => {
  if (!isTyped.value) return ''
  const mechanism = t('views.CheckEditorView.judging.mechanismTyped')
  if (typedDraft.value.backingKind === 'decision_model') {
    const vendor = typedDraft.value.decisionVendor.trim() || t('views.CheckEditorView.judging.decisionModelFallback')
    return t('views.CheckEditorView.judging.displayDecisionModel', {
      mechanism,
      vendor,
      modelClass: t('views.CheckEditorView.judging.systemOneModel'),
    })
  }
  const backend = selectedModelBackend.value
  if (!backend) {
    if (typedDraft.value.modelBackendId) {
      return t('views.CheckEditorView.judging.displayModelBackendUnknown', {
        mechanism,
        id: typedDraft.value.modelBackendId,
      })
    }
    return t('views.CheckEditorView.judging.displayModelBackendUnset', { mechanism })
  }
  return t('views.CheckEditorView.judging.displayModelBackend', {
    mechanism,
    model: backend.model_id,
    vendor: backend.provider,
    evidence: t('views.CheckEditorView.judging.confidenceModelSelfReported'),
  })
})

const clientErrors = computed(() =>
  isTyped.value && !legacyMode.value ? validateTypedJudgeDraft(typedDraft.value) : [],
)

const serverConfigErrorHeading = computed(() => {
  const code = serverConfigError.value?.code
  if (code && JUDGE_WRITE_CODES.has(code)) {
    return t(`views.CheckEditorView.judging.serverErrors.${code}`)
  }
  return t('views.CheckEditorView.judging.serverErrors.generic')
})

const deterministicConfigValid = computed(() => {
  if (!form.config_json.trim()) return false
  try {
    JSON.parse(form.config_json)
    return true
  } catch {
    return false
  }
})

const configParseError = computed(() => {
  if (isTyped.value || !form.config_json.trim()) return null
  return deterministicConfigValid.value ? null : t('views.CheckEditorView.invalid_json')
})

const configPlaceholder = computed(() => {
  return t(`views.CheckEditorView.configPlaceholder.${form.check_type || 'model_judge'}`)
})

const canSave = computed(() => {
  if (!selectedPipelineId.value || selectedPipelineId.value === '__all__') return false
  if (!form.name.trim() || !form.check_type) return false
  if (isTyped.value) return legacyMode.value || clientErrors.value.length === 0
  return deterministicConfigValid.value
})

const maxChoiceOptions = MAX_CHOICE_OPTIONS
const maxScoreLevels = MAX_SCORE_LEVELS

function rememberDeterministicDraft(): void {
  deterministicDrafts.value[deterministicType.value] = form.config_json
}

function restoreDeterministicDraft(type: DeterministicType): string {
  return deterministicDrafts.value[type]
}

function onMechanismChange(value: unknown): void {
  const mechanism = typeof value === 'string' ? value : ''
  const typed = mechanism === 'typed_questions'
  if (typed === isTyped.value) return
  if (typed) {
    rememberDeterministicDraft()
    form.check_type = 'model_judge'
    return
  }
  form.check_type = deterministicType.value
  form.config_json = restoreDeterministicDraft(deterministicType.value)
}

function onDeterministicTypeChange(value: unknown): void {
  const next = typeof value === 'string' ? value as DeterministicType : '' as DeterministicType
  if (!DETERMINISTIC_TYPES.has(next)) return
  if (next === deterministicType.value) return
  rememberDeterministicDraft()
  deterministicType.value = next
  form.check_type = next
  form.config_json = restoreDeterministicDraft(next)
}

function setQuestionType(question: QuestionDraft, value: unknown): void {
  const next = typeof value === 'string' ? value as QuestionType : '' as QuestionType
  if (next !== 'noul' && next !== 'choice' && next !== 'score') return
  question.type = next
  seedAnswerSpace(question)
}

function nextQuestionId(): string {
  let index = typedDraft.value.questions.length + 1
  while (typedDraft.value.questions.some((question) => question.id === `q${index}`)) {
    index += 1
  }
  return `q${index}`
}

function addQuestion(): void {
  typedDraft.value.questions.push(createQuestion('noul', nextQuestionId()))
}

function removeQuestion(index: number): void {
  typedDraft.value.questions.splice(index, 1)
}

function addOption(question: QuestionDraft): void {
  if (question.options.length >= MAX_CHOICE_OPTIONS) return
  question.options.push({ key: '', description: '', passing: false, score: '' })
}

function removeOption(question: QuestionDraft, index: number): void {
  question.options.splice(index, 1)
}

function addLevel(question: QuestionDraft): void {
  if (question.levels.length >= MAX_SCORE_LEVELS) return
  question.levels.push({ score: '', description: '' })
}

function removeLevel(question: QuestionDraft, index: number): void {
  question.levels.splice(index, 1)
}

function migrateLegacyConfig(): void {
  const draft = createDefaultDraft()
  // The migration action only renders while a legacy config is loaded, so the
  // buffer is non-null here; it is always the JSON.stringify of the stored row.
  const legacy = JSON.parse(legacyConfigJson.value as string) as Record<string, unknown>
  if (typeof legacy.field === 'string' && legacy.field.trim() !== '') {
    draft.field = legacy.field
  }
  typedDraft.value = draft
  legacyMode.value = false
  legacyConfigJson.value = null
}

async function loadModelBackends(): Promise<void> {
  modelBackendsError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/model-backends', {
      params: { query: { page_size: 100 } },
    })
    if (error) {
      modelBackends.value = []
      modelBackendsError.value = t('views.CheckEditorView.judging.failedToLoadBackends')
      return
    }
    modelBackends.value = (data?.items ?? []) as ModelBackendItem[]
  } catch {
    modelBackends.value = []
    modelBackendsError.value = t('views.CheckEditorView.judging.failedToLoadBackends')
  }
}

function resetForm() {
  form.name = ''
  form.node_id = '__all__'
  form.check_type = 'model_judge'
  form.config_json = ''
  form.pass_threshold = 0.8
  typedDraft.value = createDefaultDraft()
  deterministicType.value = 'regex'
  deterministicDrafts.value = { ...DETERMINISTIC_DEFAULTS }
  legacyMode.value = false
  legacyConfigJson.value = null
  serverConfigError.value = null
  editingCheckId.value = null
  formError.value = null
  formSuccess.value = null
  // Reset gate state (§3.2 — every lifecycle transition)
  resetGateState()
}

const { loading, error: pageError, data: pipelinesResp, load: loadAll } = useDataFetch(
  async () => {
    // page_size 100 is the house convention for an "all of them" selector read
    // (the API defaults to 20), so the list is not silently truncated.
    const { data, error } = await api.GET('/api/v1/pipelines', {
      params: { query: { page_size: 100 } },
    })
    // A failed read must NOT look like an empty pipeline list: an empty list is
    // exactly what a `?pipeline_id=` deep link would misread as "not found", so
    // surface the failure through the page error channel with a retry.
    if (error) return { data: undefined, error }
    return { data: data?.items ?? [], error: undefined }
  },
  { initialValue: [] as PipelineItem[] },
)

const pipelines = computed(() => (pipelinesResp.value ?? []) as PipelineItem[])

async function loadNodes() {
  if (!selectedPipelineId.value || selectedPipelineId.value === '__all__') {
    nodes.value = []
    return
  }
  nodesLoading.value = true
  nodesError.value = null
  try {
    const { data } = await api.GET('/api/v1/pipelines/{pipeline_id}/graph', {
      params: { path: { pipeline_id: selectedPipelineId.value } },
    })
    nodes.value = data?.nodes ?? []
  } catch (e) {
    nodes.value = []
    nodesError.value = t('views.CheckEditorView.failed_to_load_nodes')
    console.warn('Failed to load nodes:', e)
  } finally {
    nodesLoading.value = false
  }
}

async function loadChecks() {
  if (!selectedPipelineId.value || selectedPipelineId.value === '__all__') {
    checks.value = []
    return
  }
  checksLoading.value = true
  checksError.value = null
  try {
    const { data } = await api.GET('/api/v1/checks', {
      params: { query: { pipeline_id: selectedPipelineId.value } },
    })
    checks.value = data?.items ?? []
    // Fetch gate actions for badge display (§6.1 / criterion 16)
    await loadGateBadges()
  } catch {
    checks.value = []
    checksError.value = t('views.CheckEditorView.failed_to_load_checks')
  } finally {
    checksLoading.value = false
  }
}

async function onPipelineChange() {
  resetForm()
  deletingCheckId.value = null
  nodesError.value = null
  checksError.value = null
  syncPipelineQuery()
  await Promise.all([loadNodes(), loadChecks()])
}

/**
 * Keep the URL in sync with the pipeline selector so the page is shareable and
 * a reload restores the same pipeline. `__all__` clears the param rather than
 * writing a sentinel value into the query string.
 */
function syncPipelineQuery() {
  if (pipelineLinkNotice.value) pipelineLinkNotice.value = false
  const raw = route?.query?.pipeline_id
  const current = typeof raw === 'string' ? raw : undefined
  const next = selectedPipelineId.value === '__all__' ? undefined : selectedPipelineId.value
  if (current === next) return
  // The check id belongs to the pipeline that carried it, so a pipeline change
  // drops it rather than leaving a stale id in a shareable URL.
  replacePipelineQuery(next)
}

/**
 * Replace the `pipeline_id` query param, preserving every other param. When
 * `checkId` is omitted the `check_id` param is removed. A mount without a router
 * plugin (unit tests that drive the view directly) injects no router instance,
 * so there is nothing to sync and the update is a no-op.
 */
function replacePipelineQuery(pipelineId: string | undefined, checkId?: string) {
  if (!router?.replace) return
  const query: LocationQueryRaw = { ...route?.query, pipeline_id: pipelineId }
  if (checkId === undefined) delete query.check_id
  else query.check_id = checkId
  void router.replace({ query })
}

// The deep link is captured once on mount and stays pending until the pipeline
// list has actually loaded, so a failed read can never be mistaken for an id
// that does not exist.
const pendingPipelineDeepLink = ref<string | null>(null)
const pendingCheckDeepLink = ref<string | null>(null)

function queryString(key: string): string | undefined {
  const raw = route?.query?.[key]
  if (typeof raw === 'string') return raw
  if (Array.isArray(raw) && typeof raw[0] === 'string') return raw[0]
  return undefined
}

function captureDeepLink() {
  pendingPipelineDeepLink.value = queryString('pipeline_id') ?? null
  pendingCheckDeepLink.value = queryString('check_id') ?? null
}

/**
 * Resolve an check id named by a deep link to its definition.
 *
 * The pipeline's check list is paged by the API (default page_size 20), so an
 * check outside that first page is absent from `checks.value` even though it
 * still exists. Reading it directly keeps the row action faithful no matter how
 * many checks a pipeline has. The single-check read is unscoped by pipeline (and
 * includes soft-deleted rows for historical lookups), so the pipeline guard the
 * list lookup applied is kept here: an check that belongs to another pipeline is
 * not preselected.
 */
async function resolveLinkedCheck(
  checkId: string,
  pipelineId: string,
): Promise<CheckDefinition | null> {
  const inList = checks.value.find(e => e.id === checkId)
  if (inList) return inList
  try {
    const { data } = await api.GET('/api/v1/checks/{check_id}', {
      params: { path: { check_id: checkId } },
    })
    // openapi-fetch resolves a non-2xx as `{ data: undefined, error }` — it
    // never throws — so a missing check simply has no data and is treated as
    // "nothing to preselect".
    const fetched = (data ?? null) as CheckDefinition | null
    if (fetched?.pipeline_id === pipelineId) return fetched
  } catch {
    // Network-level failure only — treat as "no such check".
  }
  return null
}

/**
 * Resolve the `?pipeline_id=` / `?check_id=` deep link from the checks list.
 *
 * - list not loaded yet (a read is in flight, or it failed): keep the link
 *   pending — the page already shows the load error with a retry, and a failed
 *   read is not evidence that the pipeline is missing;
 * - id resolves: select that pipeline, load its nodes and checks, then open the
 *   requested check so a row click lands on the check it named. The check is
 *   fetched directly when it falls outside the pipeline's paged check list;
 * - id genuinely absent from a LOADED list: fall back to the all-pipelines
 *   state with a visible notice — never a blank editor — and drop the stale id
 *   from the URL so a reload does not repeat the message.
 */
async function applyPipelineDeepLink() {
  const linkedPipelineId = pendingPipelineDeepLink.value
  if (!linkedPipelineId) return
  if (pageError.value) return
  if (pipelines.value.some(p => p.id === linkedPipelineId)) {
    pendingPipelineDeepLink.value = null
    selectedPipelineId.value = linkedPipelineId
    await onPipelineChange()
    const linkedCheckId = pendingCheckDeepLink.value
    pendingCheckDeepLink.value = null
    if (linkedCheckId) {
      const checkItem = await resolveLinkedCheck(linkedCheckId, linkedPipelineId)
      // An check that no longer exists in this pipeline is not an error: the
      // editor simply opens on the pipeline with nothing preselected.
      if (checkItem) void startEdit(checkItem)
    }
    return
  }
  pendingPipelineDeepLink.value = null
  pendingCheckDeepLink.value = null
  selectedPipelineId.value = '__all__'
  pipelineLinkNotice.value = true
  replacePipelineQuery(undefined)
}

/** Retry the pipelines read, then resolve a still-pending deep link. */
async function retryPageLoad() {
  await loadAll()
  await applyPipelineDeepLink()
}

/**
 * The config this save will send.
 *
 * Typed: the builder's exact wire payload (ADR 066 D4). A legacy definition in
 * read-only mode re-sends its stored config unchanged, so a metadata edit does
 * not silently migrate it — migration is an explicit author action.
 */
function buildConfigForSave(): Record<string, unknown> {
  if (isTyped.value) {
    if (legacyMode.value && legacyConfigJson.value !== null) {
      return JSON.parse(legacyConfigJson.value) as Record<string, unknown>
    }
    return buildTypedJudgeConfig(typedDraft.value)
  }
  return JSON.parse(form.config_json) as Record<string, unknown>
}

function buildCheckBody(configParsed: Record<string, unknown>) {
  return {
    pipeline_id: selectedPipelineId.value,
    node_id: form.node_id === '__all__' ? null : form.node_id,
    name: form.name.trim(),
    check_type: form.check_type,
    config_json: configParsed,
    pass_threshold: form.pass_threshold,
  }
}

// Phase 1 result: `ok: false` means the write failed (formError is set);
// `checkId: null` means the create succeeded but the response carried no id —
// the original flow still reported success in that case, so the two must stay
// distinguishable.
type PersistCheckResult = { ok: true; checkId: string | null } | { ok: false }

/**
 * Surface a failed check write. The judge chokepoint's typed 422 codes
 * (``judge_config_*`` / ``judge_backend_*``) render inline next to the builder
 * — the server stays authoritative and the client mirror cannot check backend
 * existence, ownership or activity.
 */
function handleCheckWriteError(error: unknown): void {
  const code =
    typeof (error as { code?: unknown } | null)?.code === 'string'
      ? (error as { code: string }).code
      : null
  if (code?.startsWith('judge_')) {
    serverConfigError.value = { code, message: formatApiError(error) }
    formError.value = null
    return
  }
  serverConfigError.value = null
  formError.value = formatApiError(error)
}

// Phase 1: persist the check definition itself.
async function persistCheck(configParsed: Record<string, unknown>): Promise<PersistCheckResult> {
  try {
    const checkId = editingCheckId.value
    if (checkId) {
      const res = await api.PUT('/api/v1/checks/{check_id}', {
        params: { path: { check_id: checkId } },
        body: buildCheckBody(configParsed),
      })
      // openapi-fetch resolves non-2xx as { data: undefined, error } — it never
      // throws, so the envelope error must be handled here.
      if (res.error) {
        handleCheckWriteError(res.error)
        return { ok: false }
      }
      return { ok: true, checkId }
    }
    const { data: created, error } = await api.POST('/api/v1/checks', {
      body: buildCheckBody(configParsed),
    })
    if (error) {
      handleCheckWriteError(error)
      return { ok: false }
    }
    const createdId = typeof created?.id === 'string' ? created.id : null
    if (createdId) {
      track(ANALYTICS_EVENTS.CHECK_CREATED, { check_id: createdId })
    }
    return { ok: true, checkId: createdId }
  } catch (e: unknown) {
    formError.value = formatApiError(e)
    return { ok: false }
  }
}

async function saveCheck() {
  if (!canSave.value) return

  // Capture before any state mutation: on the create path editingCheckId is
  // null, and savedCheckId (the new id) must not be read as "was editing".
  const wasEditing = editingCheckId.value !== null
  saving.value = true
  formError.value = null
  formSuccess.value = null
  serverConfigError.value = null
  gateError.value = false

  let configParsed: Record<string, unknown> = {}
  try {
    configParsed = buildConfigForSave()
  } catch {
    formError.value = t('views.CheckEditorView.config_json_is_invalid')
    saving.value = false
    return
  }

  const persisted = await persistCheck(configParsed)
  if (!persisted.ok) {
    saving.value = false
    return
  }

  // Phase 2 is skipped when the create returned no id (nothing to attach the
  // gate to) — the check half still reports success, as before.
  const gateSaved = persisted.checkId
    ? await persistPolicyGateIfModified(persisted.checkId)
    : true
  if (!gateSaved) {
    gateError.value = true
    gatePendingCheckId.value = persisted.checkId
    formSuccess.value = wasEditing
      ? t('views.CheckEditorView.check_updated')
      : t('views.CheckEditorView.check_created')
    await loadChecks()
    saving.value = false
    return
  }

  // Reset and show success
  resetForm()
  formSuccess.value = wasEditing
    ? t('views.CheckEditorView.check_updated')
    : t('views.CheckEditorView.check_created')
  await loadChecks()
  saving.value = false
}

async function startEdit(ev: CheckDefinition) {
  // §3.2 dirty-gate guard: prompt when switching checks with unsaved gate changes
  if (editingCheckId.value !== null && !(await confirmGateDirty())) return
  editingCheckId.value = ev.id
  form.name = ev.name
  form.node_id = ev.node_id ?? '__all__'
  form.check_type = ev.check_type
  form.pass_threshold = ev.pass_threshold ?? 0.8
  formError.value = null
  formSuccess.value = null
  serverConfigError.value = null
  legacyMode.value = false
  legacyConfigJson.value = null
  deterministicDrafts.value = { ...DETERMINISTIC_DEFAULTS }

  if (ev.check_type === 'model_judge') {
    const draft = draftFromConfig(ev.config_json)
    if (draft) {
      typedDraft.value = draft
      form.config_json = ''
    } else {
      // ADR 066 D8: a stored legacy prompt blob is readable but immutable.
      // Editing its config must migrate it, so the author gets an explicit
      // migration action instead of a silent rewrite on save.
      legacyMode.value = true
      legacyConfigJson.value = JSON.stringify(ev.config_json, null, 2)
      typedDraft.value = createDefaultDraft()
      form.config_json = ''
    }
  } else {
    deterministicType.value = DETERMINISTIC_TYPES.has(ev.check_type as DeterministicType)
      ? (ev.check_type as DeterministicType)
      : 'regex'
    form.config_json = JSON.stringify(ev.config_json, null, 2)
    deterministicDrafts.value = {
      ...DETERMINISTIC_DEFAULTS,
      [deterministicType.value]: form.config_json,
    }
    typedDraft.value = createDefaultDraft()
  }
  // Fetch gate state for this check (§3.2 — switching checks re-populates)
  void fetchPolicyGate(ev.id)
}

function confirmDelete(id: string) {
  deletingCheckId.value = id
  deleting.value = false
}

async function deleteCheck(id: string) {
  deleting.value = true
  try {
    await api.DELETE('/api/v1/checks/{check_id}', {
      params: { path: { check_id: id } },
    })
    checks.value = checks.value.filter(e => e.id !== id)
    deletingCheckId.value = null
  } catch (e: unknown) {
    const errMsg = formatApiError(e)
    if (errMsg.toLowerCase().includes('not found') || errMsg.includes('404')) {
      formError.value = t('views.CheckEditorView.check_already_deleted')
    } else {
      formError.value = errMsg
    }
  } finally {
    deleting.value = false
  }
}

async function handleCancel() {
  if (!(await confirmGateDirty())) return
  resetForm()
}

onMounted(async () => {
  planStore.fetchPlan()
  // FAR-2620: resolve the caller's live permission list so the delete
  // affordance mirrors the endpoint. Deduped by the store and fail closed —
  // an unresolved list simply keeps the destructive action hidden. Only when
  // this session has an authenticated principal: with no token the read is a
  // guaranteed 401 and every gate below already denies.
  if (jwtPayload.value !== null) void planStore.fetchPermissions()
  // The typed builder's backing axis needs the org's model backends. A failure
  // is non-fatal: the select stays empty and shows an inline message.
  void loadModelBackends()
  // Resolve `?pipeline_id=` only once the pipeline list is known — that is
  // what makes an unknown id distinguishable from a not-yet-loaded one.
  captureDeepLink()
  await loadAll()
  await applyPipelineDeepLink()
})
</script>
