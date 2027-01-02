// Typed-question builder coverage for the check editor (ADR 066 D4/D19).
// Companion to CheckEditorView.spec.ts (CRUD) and
// CheckEditorViewPolicyGate.spec.ts (policy gate). Assertions target DOM state
// and the emitted request body, never the server's internals.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createI18n } from 'vue-i18n'
import { nextTick } from 'vue'
import type { components } from '../lib/api/schema'

type ProblemDetail = components['schemas']['ProblemDetail']

interface ApiResult {
  data?: unknown
  error?: Partial<ProblemDetail>
}

interface GetInit {
  params?: unknown
}

interface CheckWriteBody {
  config_json: Record<string, unknown>
  [key: string]: unknown
}

interface WriteInit {
  params?: unknown
  body: CheckWriteBody
}

const { apiGet, apiPost, apiPut, apiDelete } = vi.hoisted(() => ({
  apiGet: vi.fn<(url: string, init?: GetInit) => Promise<ApiResult>>(),
  apiPost: vi.fn<(url: string, init: WriteInit) => Promise<ApiResult>>(),
  apiPut: vi.fn<(url: string, init: WriteInit) => Promise<ApiResult>>(),
  apiDelete: vi.fn<(url: string, init?: GetInit) => Promise<ApiResult>>(),
}))

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  api: {
    GET: apiGet,
    POST: apiPost,
    PUT: apiPut,
    PATCH: vi.fn(),
    DELETE: apiDelete,
  },
}))

import CheckEditorView from '../views/CheckEditorView.vue'
import enUS from '../locales/en-US.js'
import {
  MAX_CHOICE_OPTIONS,
  MAX_SCORE_LEVELS,
  buildTypedJudgeConfig,
  type QuestionDraft,
  type TypedJudgeDraft,
} from '../components/check/typedJudge'
import { usePlanStore } from '../stores/planStore'
import fixtures from './fixtures/typed-judge-payload.json'

const CHECK_PUT_URL = '/api/v1/checks/{check_id}'

function ok(data: unknown): ApiResult {
  return { data, error: undefined }
}

function checkItem(over: Record<string, unknown> = {}) {
  return {
    id: 'check-1',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Existing Check',
    check_type: 'regex',
    config_json: { pattern: '.*' },
    pass_threshold: 0.9,
    suite_id: null,
    created_by: 'user-1',
    ...over,
  }
}

let checksList: Record<string, unknown>[] = []
let modelBackends: Record<string, unknown>[] = []

interface RouterOverrides {
  modelBackends?: () => ApiResult
}

function installRouter(overrides: RouterOverrides = {}) {
  apiGet.mockImplementation(async (url: string) => {
    if (url === '/api/v1/pipelines') {
      return ok({ items: [{ id: 'p1', name: 'P One', description: null }] })
    }
    if (url === '/api/v1/pipelines/{pipeline_id}/graph') return ok({ nodes: [] })
    if (url === '/api/v1/checks') return ok({ items: checksList })
    if (url === '/api/v1/plan') {
      return ok({
        license: { tier: 'community' },
        dev_mode: false,
        flags: [{ name: 'eval_system', currently_active: true }],
      })
    }
    if (url === '/api/v1/model-backends') {
      if (overrides.modelBackends) return overrides.modelBackends()
      return ok({ items: modelBackends })
    }
    if (url === '/api/v1/admin/feature-flags') {
      return ok({
        license: { tier: 'community' },
        dev_mode: false,
        flags: [{ name: 'eval_system', currently_active: true }],
      })
    }
    if (url === '/api/v1/admin/license') return ok({ tier: 'community' })
    if (url === '/api/v1/admin/tiers') return ok({ tiers: [] })
    return ok({ items: [] })
  })
  apiPost.mockImplementation(async (url: string) => {
    if (url === '/api/v1/checks') return ok({ id: 'new-check' })
    return ok({})
  })
  apiPut.mockImplementation(async () => ok({}))
  apiDelete.mockImplementation(async () => ok(null))
}

const viewStubs = {
  FeatureGate: { template: '<div><slot /></div>' },
  LoadingSpinner: true,
  ErrorAlert: true,
  PageHeader: { template: '<div />' },
}

// Unmount every wrapper after its test so pending plan/backend requests cannot
// settle into a later spec's shared API mock.
enableAutoUnmount(afterEach)

function mountView() {
  // A fresh i18n instance per mount avoids re-registering the same plugin on a
  // second app, which would emit duplicate-component warnings.
  const i18n = createI18n({
    legacy: false,
    locale: 'en-US',
    messages: { 'en-US': enUS },
  })
  return mount(CheckEditorView, { global: { plugins: [i18n], stubs: viewStubs } })
}

async function flush() {
  await flushPromises()
  await nextTick()
}

type ViewWrapper = ReturnType<typeof mountView>

interface CheckEditorFormState {
  name: string
  node_id: string
  check_type: string
  config_json: string
  pass_threshold: number
}

interface CheckEditorVm {
  selectedPipelineId: string
  onPipelineChange: () => Promise<void>
  typedDraft: TypedJudgeDraft
  mechanismOptions: { value: string; label: string }[]
  onMechanismChange: (value: unknown) => void
  onDeterministicTypeChange: (value: unknown) => void
  setQuestionType: (question: QuestionDraft, value: unknown) => void
  nextQuestionId: () => string
  addOption: (question: QuestionDraft) => void
  addLevel: (question: QuestionDraft) => void
  form: CheckEditorFormState
  formError: string | null
  deterministicType: 'regex' | 'json_schema' | 'custom_function'
  backingPreview: string
}

function isCheckEditorVm(value: unknown): value is CheckEditorVm {
  if (typeof value !== 'object' || value === null) return false
  if (!('form' in value) || typeof value.form !== 'object' || value.form === null) return false
  if (!('typedDraft' in value) || typeof value.typedDraft !== 'object' || value.typedDraft === null) {
    return false
  }
  if (!('mechanismOptions' in value) || !Array.isArray(value.mechanismOptions)) return false
  return (
    'selectedPipelineId' in value &&
    'onPipelineChange' in value &&
    typeof value.onPipelineChange === 'function' &&
    'onMechanismChange' in value &&
    typeof value.onMechanismChange === 'function' &&
    'onDeterministicTypeChange' in value &&
    typeof value.onDeterministicTypeChange === 'function' &&
    'setQuestionType' in value &&
    typeof value.setQuestionType === 'function' &&
    'nextQuestionId' in value &&
    typeof value.nextQuestionId === 'function' &&
    'addOption' in value &&
    typeof value.addOption === 'function' &&
    'addLevel' in value &&
    typeof value.addLevel === 'function' &&
    'formError' in value &&
    'deterministicType' in value &&
    'backingPreview' in value
  )
}

function vmOf(wrapper: ViewWrapper): CheckEditorVm {
  const vm: unknown = wrapper.vm
  if (!isCheckEditorVm(vm)) {
    throw new Error('CheckEditorView vm is missing its expected setup state')
  }
  return vm
}

async function selectPipeline(wrapper: ViewWrapper) {
  const vm = vmOf(wrapper)
  vm.selectedPipelineId = 'p1'
  await vm.onPipelineChange()
}

async function openEditor(wrapper: ViewWrapper, checkId: string) {
  const index = checksList.findIndex((item) => item.id === checkId)
  await wrapper.findAll('[data-testid="check-editor-edit"]')[index].trigger('click')
  await flush()
}

function typedDraft(wrapper: ViewWrapper): TypedJudgeDraft {
  return vmOf(wrapper).typedDraft
}

function callTo(url: string) {
  return apiPost.mock.calls.find((call) => call[0] === url)
}

/**
 * Open a real PrimeVue Select and pick an option. PrimeVue 5 moves selection
 * on click (mousedown only focuses), so follow a real pointer. This exercises
 * the `#option` slot and the `update:model-value` handler, not just render.
 */
async function chooseOption(wrapper: ViewWrapper, testid: string, value: string) {
  const select = wrapper.find(`[data-testid="${testid}"]`)
  expect(select.exists(), `select ${testid} exists`).toBe(true)
  await select.trigger('click')
  await flush()
  const option = wrapper.find(`.p-select-option [data-value="${value}"]`)
  expect(option.exists(), `option ${value} for ${testid} exists`).toBe(true)
  await option.trigger('mousedown')
  await option.trigger('click')
  await flush()
}

describe('CheckEditorView — typed question builder', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    const plan = usePlanStore()
    plan.features = { eval_system: true }
    plan.loaded = true
    checksList = []
    modelBackends = []
    installRouter()
  })

  it('offers only the two mechanisms on the first axis, then the backing on the second', async () => {
    const wrapper = mountView()
    await flush()

    const vm = vmOf(wrapper)
    expect(vm.mechanismOptions.map((option) => option.label)).toEqual([
      'Typed questions',
      'Deterministic',
    ])

    // Typed questions is the default mechanism: the backing axis is present and
    // the deterministic sub-axis is not.
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-deterministic-type"]').exists()).toBe(false)

    vm.onMechanismChange('deterministic')
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-deterministic-type"]').exists()).toBe(true)
    expect(wrapper.find('textarea[data-testid="check-editor-config"]').exists()).toBe(true)

    vm.onMechanismChange('typed_questions')
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(true)
    expect(wrapper.find('div[data-testid="check-editor-config"]').exists()).toBe(true)
  })

  it('labels a model-backed judge with the model, vendor and self-reported confidence — never the decision-model phrase', async () => {
    modelBackends = [
      {
        id: '11111111-1111-4111-8111-111111111111',
        name: 'Claude',
        display_name: 'Claude',
        provider: 'anthropic',
        model_id: 'claude-3-5-sonnet',
      },
    ]
    const wrapper = mountView()
    await flush()
    typedDraft(wrapper).modelBackendId = '11111111-1111-4111-8111-111111111111'
    await nextTick()

    const preview = wrapper.find('[data-testid="check-editor-backing-preview"]')
    expect(preview.text()).toBe(
      'Typed questions — claude-3-5-sonnet via anthropic (LLM, self-reported confidence)',
    )
    expect(preview.text()).not.toContain('System One')
  })

  it('labels a decision-model backing from the single locale model-class value', async () => {
    const wrapper = mountView()
    await flush()
    typedDraft(wrapper).backingKind = 'decision_model'
    typedDraft(wrapper).decisionVendor = 'Jev'
    await nextTick()

    expect(wrapper.find('[data-testid="check-editor-backing-preview"]').text()).toBe(
      'Typed questions — Jev (System One model)',
    )
  })

  it('shows the hosted-egress disclosure and opt-in checkbox for a decision-model backing', async () => {
    const wrapper = mountView()
    await flush()
    expect(wrapper.find('[data-testid="check-editor-backing-hosted-egress"]').exists()).toBe(false)

    await chooseOption(wrapper, 'check-editor-backing-kind', 'decision_model')

    expect(wrapper.find('[data-testid="check-editor-backing-hosted-egress"]').exists()).toBe(true)
    const disclosure = wrapper.find('[data-testid="check-editor-backing-hosted-egress-disclosure"]')
    expect(disclosure.exists()).toBe(true)
    expect(disclosure.text()).toContain('hosted')
    expect(disclosure.text()).toContain('off the deployment')
    expect(typedDraft(wrapper).hostedEgressOptIn).toBe(false)
  })

  it('blocks saving a decision-model judge until the hosted-egress opt-in is ticked, then emits allow_hosted_egress', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Hosted judge')
    await chooseOption(wrapper, 'check-editor-backing-kind', 'decision_model')
    await wrapper.find('[data-testid="check-editor-backing-vendor"]').setValue('Jev')
    await nextTick()

    expect(wrapper.find('[data-testid="check-editor-client-errors"]').text()).toContain(
      'hosted and sends evaluated content off the deployment',
    )
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()
    expect(callTo('/api/v1/checks')).toBeUndefined()

    await wrapper.find('[data-testid="check-editor-backing-hosted-egress"]').setValue(true)
    await nextTick()
    expect(typedDraft(wrapper).hostedEgressOptIn).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-client-errors"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-backing-hosted-egress-disclosure"]').text()).toContain(
      'off the deployment',
    )
    const built = buildTypedJudgeConfig(typedDraft(wrapper))
    expect(built.backing).toEqual({
      kind: 'decision_model',
      vendor: 'Jev',
      allow_hosted_egress: true,
    })
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeUndefined()
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const post = callTo('/api/v1/checks')
    expect(post?.[1].body.config_json.backing).toEqual({
      kind: 'decision_model',
      vendor: 'Jev',
      allow_hosted_egress: true,
    })
  })

  it('restores an opted-in decision-model fixture into the editor and re-emits it', async () => {
    checksList = [
      checkItem({
        id: 'check-decision',
        check_type: 'model_judge',
        config_json: fixtures.decisionModelJudge,
      }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-decision')

    expect(typedDraft(wrapper).backingKind).toBe('decision_model')
    expect(typedDraft(wrapper).hostedEgressOptIn).toBe(true)
    expect(
      (wrapper.find('[data-testid="check-editor-backing-hosted-egress"]').element as HTMLInputElement)
        .checked,
    ).toBe(true)
    expect(buildTypedJudgeConfig(typedDraft(wrapper))).toEqual(fixtures.decisionModelJudge)
  })

  it('restores a stored decision-model config without the opt-in unchecked and blocks saving', async () => {
    const legacy = structuredClone(fixtures.decisionModelJudge) as Record<string, unknown>
    delete (legacy.backing as Record<string, unknown>).allow_hosted_egress
    checksList = [
      checkItem({
        id: 'check-legacy-decision',
        check_type: 'model_judge',
        config_json: legacy,
      }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-legacy-decision')

    expect(typedDraft(wrapper).hostedEgressOptIn).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-client-errors"]').text()).toContain(
      'hosted and sends evaluated content off the deployment',
    )
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
  })

  it('blocks a derivation verdict and explains why typed judges are the wrong instrument', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Derivation check')
    typedDraft(wrapper).verdictKind = 'derivation'
    await nextTick()

    const warning = wrapper.find('[data-testid="check-editor-derivation-warning"]')
    expect(warning.exists()).toBe(true)
    expect(warning.text()).toContain('weakest')
    expect(warning.text()).toContain('must be computed')
    expect(warning.attributes('role')).toBe('alert')
    expect(warning.attributes('aria-live')).toBe('assertive')
    const clientErrors = wrapper.find('[data-testid="check-editor-client-errors"]')
    expect(clientErrors.attributes('aria-live')).toBe('polite')
    expect(clientErrors.text()).toContain(
      'Derivation checks are not supported by typed questions',
    )
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
    expect(callTo('/api/v1/checks')).toBeUndefined()
  })

  it('mirrors the server bounds client-side: removing every question blocks the save', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('No questions')
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeUndefined()

    await wrapper.find('[data-testid="check-editor-question-remove"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="check-editor-client-errors"]').text()).toContain(
      'Add at least one question.',
    )
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
  })

  it('surfaces the server typed 422 code inline instead of a blind submit failure', async () => {
    apiPost.mockResolvedValueOnce({
      data: undefined,
      error: {
        type: 'urn:problem:modulo:validation_error',
        title: 'Validation Error',
        status: 422,
        detail: 'verdict_kind=derivation is not supported by typed judgment in v1',
        code: 'judge_verdict_kind_unsupported',
      },
    })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Server rejects')
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const serverError = wrapper.find('[data-testid="check-editor-server-error"]')
    expect(serverError.exists()).toBe(true)
    expect(serverError.attributes('role')).toBe('alert')
    expect(serverError.attributes('aria-live')).toBe('assertive')
    expect(serverError.text()).toContain('Derivation checks are not supported by typed questions.')
    expect(serverError.text()).toContain(
      'verdict_kind=derivation is not supported by typed judgment in v1',
    )
    expect(vmOf(wrapper).formError).toBeNull()
  })

  it('keeps a legacy prompt judge read-only and sends its config unchanged on a metadata edit', async () => {
    checksList = [
      checkItem({
        check_type: 'model_judge',
        config_json: { field: 'output', instructions: 'Legacy prompt' },
      }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    expect(wrapper.find('[data-testid="check-editor-legacy-notice"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(false)

    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const put = apiPut.mock.calls.find((call) => call[0] === CHECK_PUT_URL)
    expect(put?.[1].body.config_json).toEqual({ field: 'output', instructions: 'Legacy prompt' })
  })

  it('migrates a legacy judge only on an explicit action, then emits the typed payload', async () => {
    checksList = [
      checkItem({
        check_type: 'model_judge',
        config_json: { field: 'output.text', instructions: 'Legacy prompt' },
      }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    await wrapper.find('[data-testid="check-editor-migrate-legacy"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-legacy-notice"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(true)
    // The legacy judged field is carried into the migrated draft.
    expect(typedDraft(wrapper).field).toBe('output.text')

    // Capture the emitted payload before the save resets the form.
    const expected = buildTypedJudgeConfig(typedDraft(wrapper))
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const put = apiPut.mock.calls.find((call) => call[0] === CHECK_PUT_URL)
    expect(put?.[1].body.config_json).toEqual(expected)
    expect(put?.[1].body.config_json.answer_contract).toBe('typed_questions')
  })

  it('seeds a legal answer space when a question type changes', async () => {
    const wrapper = mountView()
    await flush()

    const vm = vmOf(wrapper)
    vm.setQuestionType(vm.typedDraft.questions[0], 'choice')
    await nextTick()
    expect(wrapper.findAll('[data-testid="check-editor-question-option-key"]')).toHaveLength(2)

    vm.setQuestionType(vm.typedDraft.questions[0], 'score')
    await nextTick()
    expect(wrapper.findAll('[data-testid="check-editor-question-level-score"]')).toHaveLength(2)
  })

  it('sends the builder payload as config_json on create', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Typed check')

    const expected = buildTypedJudgeConfig(typedDraft(wrapper))
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const post = callTo('/api/v1/checks')
    expect(post?.[1].body.config_json).toEqual(expected)
    expect(post?.[1].body.config_json.answer_contract).toBe('typed_questions')
    expect(post?.[1].body.config_json).not.toHaveProperty('pass_threshold')
  })
})

// ---------------------------------------------------------------------------
// Interaction coverage: drive the real controls so the template's v-model
// handlers, scoped #option slots and every panel branch are exercised.
// ---------------------------------------------------------------------------

const TYPED_CONFIG = {
  answer_contract: 'typed_questions',
  field: 'output',
  backing: { kind: 'model_backend' },
  questions: [
    {
      id: 'verdict',
      type: 'noul',
      instructions: '',
      criteria: [],
      weight: 1,
      required: true,
      min_pass_confidence: 0.5,
    },
  ],
  pass_rule: { kind: 'weighted_score_at_least', threshold: 0.5 },
  verdict_kind: 'assessment',
}

describe('CheckEditorView — typed builder interaction coverage', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    const plan = usePlanStore()
    plan.features = { eval_system: true }
    plan.loaded = true
    checksList = []
    modelBackends = []
    installRouter()
  })

  it('drives the mechanism and deterministic axes through the real selects', async () => {
    const wrapper = mountView()
    await flush()

    // Empty backend list renders its own guidance (not an error).
    expect(wrapper.text()).toContain('No model backends are configured for this organization yet.')

    await chooseOption(wrapper, 'check-editor-check-type', 'deterministic')
    expect(wrapper.find('textarea[data-testid="check-editor-config"]').exists()).toBe(true)
    const vm = vmOf(wrapper)
    expect(vm.form.check_type).toBe('regex')

    await chooseOption(wrapper, 'check-editor-deterministic-type', 'json_schema')
    expect(vm.form.check_type).toBe('json_schema')
    expect(vm.form.config_json).toContain('"schema"')

    // An unknown deterministic type is ignored rather than corrupting the form.
    vm.onDeterministicTypeChange('bogus')
    expect(vm.form.check_type).toBe('json_schema')

    // Empty config is not saveable and is not reported as invalid JSON.
    vm.form.config_json = ''
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).not.toContain('Invalid JSON')

    await chooseOption(wrapper, 'check-editor-check-type', 'typed_questions')
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(true)
  })

  it('preserves authored deterministic JSON across mechanism and type round-trips (STATE-4)', async () => {
    const wrapper = mountView()
    await flush()
    const vm = vmOf(wrapper)

    await chooseOption(wrapper, 'check-editor-check-type', 'deterministic')
    expect(vm.form.check_type).toBe('regex')

    const authoredRegex = '{\n  "pattern": "authored",\n  "field": "output"\n}'
    vm.form.config_json = authoredRegex
    await nextTick()

    // Re-selecting the current mechanism is a no-op, not a reset.
    vm.onMechanismChange('deterministic')
    expect(vm.form.config_json).toBe(authoredRegex)

    // A mechanism round-trip restores the authored document, not the default.
    await chooseOption(wrapper, 'check-editor-check-type', 'typed_questions')
    vm.onMechanismChange('typed_questions')
    await chooseOption(wrapper, 'check-editor-check-type', 'deterministic')
    expect(vm.form.check_type).toBe('regex')
    expect(vm.form.config_json).toBe(authoredRegex)

    // Per-type drafts survive switching to another type and back.
    const authoredSchema = '{"schema":{"type":"string"}}'
    await chooseOption(wrapper, 'check-editor-deterministic-type', 'json_schema')
    vm.form.config_json = authoredSchema
    await nextTick()
    // Re-selecting the current type is a no-op, not a reset.
    vm.onDeterministicTypeChange('json_schema')
    expect(vm.form.config_json).toBe(authoredSchema)

    await chooseOption(wrapper, 'check-editor-deterministic-type', 'regex')
    expect(vm.form.check_type).toBe('regex')
    expect(vm.form.config_json).toBe(authoredRegex)
    await chooseOption(wrapper, 'check-editor-deterministic-type', 'json_schema')
    expect(vm.form.check_type).toBe('json_schema')
    expect(vm.form.config_json).toBe(authoredSchema)
  })

  it('drives the backing axis and labels both backings', async () => {
    modelBackends = [
      {
        id: '11111111-1111-4111-8111-111111111111',
        name: 'Claude fallback name',
        display_name: '',
        provider: 'anthropic',
        model_id: 'claude-3-5-sonnet',
      },
    ]
    const wrapper = mountView()
    await flush()

    // Non-empty list with nothing selected.
    expect(wrapper.text()).toContain('No backend selected: the judge will record a configuration error')

    await chooseOption(wrapper, 'check-editor-backing-model', '11111111-1111-4111-8111-111111111111')
    expect(wrapper.find('[data-testid="check-editor-backing-preview"]').text()).toBe(
      'Typed questions — claude-3-5-sonnet via anthropic (LLM, self-reported confidence)',
    )

    // A stored id the loaded list cannot resolve is not shown as "none selected".
    typedDraft(wrapper).modelBackendId = 'unknown-backend'
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-backing-preview"]').text()).toBe(
      'Typed questions — model backend unknown-backend (unavailable)',
    )

    await chooseOption(wrapper, 'check-editor-backing-kind', 'decision_model')
    await wrapper.find('[data-testid="check-editor-backing-vendor"]').setValue('Jev')
    await wrapper.find('[data-testid="check-editor-backing-model-class"]').setValue('system_one')
    expect(typedDraft(wrapper).decisionModelClass).toBe('system_one')
    expect(wrapper.find('[data-testid="check-editor-backing-preview"]').text()).toBe(
      'Typed questions — Jev (System One model)',
    )

    // Empty vendor falls back to the generic class label.
    await wrapper.find('[data-testid="check-editor-backing-vendor"]').setValue('')
    expect(wrapper.find('[data-testid="check-editor-backing-preview"]').text()).toBe(
      'Typed questions — decision model (System One model)',
    )

    await chooseOption(wrapper, 'check-editor-backing-kind', 'model_backend')
    typedDraft(wrapper).modelBackendId = ''
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-backing-preview"]').text()).toBe(
      'Typed questions — no model backend selected',
    )
  })

  it('drives the verdict, field, context and timeout controls', async () => {
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Controls')

    await chooseOption(wrapper, 'check-editor-verdict-kind', 'derivation')
    expect(wrapper.find('[data-testid="check-editor-derivation-warning"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
    await chooseOption(wrapper, 'check-editor-verdict-kind', 'assessment')

    await wrapper.find('[data-testid="check-editor-field"]').setValue('output.text')
    expect(typedDraft(wrapper).field).toBe('output.text')
    await wrapper.find('[data-testid="check-editor-judge-whole-output"]').setValue(true)
    expect(
      (wrapper.find('[data-testid="check-editor-field"]').element as HTMLInputElement).disabled,
    ).toBe(true)
    await wrapper.find('[data-testid="check-editor-context-fields"]').setValue('input, output.metadata')
    await wrapper.find('[data-testid="check-editor-pass-rule-threshold"]').setValue('0.7')
    await wrapper.find('[data-testid="check-editor-timeout-question"]').setValue('12')
    await wrapper.find('[data-testid="check-editor-timeout-definition"]').setValue('50')

    // Vue's v-model casts a number input to a number (a cleared field stays '').
    expect(typedDraft(wrapper).threshold).toBe(0.7)
    expect(typedDraft(wrapper).perQuestionSeconds).toBe(12)
    expect(typedDraft(wrapper).perDefinitionSeconds).toBe(50)
  })

  it('edits a noul question and covers add/remove + id generation', async () => {
    const wrapper = mountView()
    await flush()

    await wrapper.find('[data-testid="check-editor-question-id"]').setValue('accuracy')
    await wrapper.find('[data-testid="check-editor-question-instructions"]').setValue('Is it accurate?')
    await wrapper
      .find('[data-testid="check-editor-question-criteria"]')
      .setValue('No facts invented\nNo hedging')
    await wrapper.find('[data-testid="check-editor-question-weight"]').setValue('2')
    await wrapper.find('[data-testid="check-editor-question-min-confidence"]').setValue('0.8')
    await wrapper.find('[data-testid="check-editor-question-required"]').setValue(true)

    expect(typedDraft(wrapper).questions[0]).toMatchObject({
      id: 'accuracy',
      instructions: 'Is it accurate?',
      weight: 2,
      minPassConfidence: 0.8,
      required: true,
    })

    await wrapper.find('[data-testid="check-editor-question-add"]').trigger('click')
    await nextTick()
    expect(typedDraft(wrapper).questions).toHaveLength(2)

    // Force the id-collision loop in nextQuestionId.
    typedDraft(wrapper).questions[1].id = 'q3'
    expect(vmOf(wrapper).nextQuestionId()).toBe('q4')
    await wrapper.find('[data-testid="check-editor-question-add"]').trigger('click')
    await nextTick()
    expect(typedDraft(wrapper).questions).toHaveLength(3)

    await wrapper.findAll('[data-testid="check-editor-question-remove"]')[2].trigger('click')
    await nextTick()
    expect(typedDraft(wrapper).questions).toHaveLength(2)
  })

  it('edits a choice question, including option add/remove and the cap', async () => {
    const wrapper = mountView()
    await flush()

    await chooseOption(wrapper, 'check-editor-question-type', 'choice')
    expect(wrapper.findAll('[data-testid="check-editor-question-option-key"]')).toHaveLength(2)

    const keys = wrapper.findAll('[data-testid="check-editor-question-option-key"]')
    await keys[0].setValue('neutral')
    await keys[1].setValue('friendly')
    const descriptions = wrapper.findAll('[data-testid="check-editor-question-option-description"]')
    await descriptions[0].setValue('Plain')
    await descriptions[1].setValue('Warm')
    await wrapper.findAll('[data-testid="check-editor-question-option-passing"]')[0].setValue(true)
    const scores = wrapper.findAll('[data-testid="check-editor-question-option-score"]')
    await scores[0].setValue('1')
    await scores[1].setValue('0.5')

    await wrapper.find('[data-testid="check-editor-question-add-option"]').trigger('click')
    await nextTick()
    expect(wrapper.findAll('[data-testid="check-editor-question-option-key"]')).toHaveLength(3)

    await wrapper.findAll('[data-testid="check-editor-question-remove-option"]')[2].trigger('click')
    await nextTick()
    expect(wrapper.findAll('[data-testid="check-editor-question-option-key"]')).toHaveLength(2)

    // Cap branch: at MAX the add control is disabled and addOption is a no-op.
    const question = typedDraft(wrapper).questions[0]
    question.options = Array.from({ length: MAX_CHOICE_OPTIONS }, (_, index) => ({
      key: `k${index}`,
      description: '',
      passing: index === 0,
      score: '',
    }))
    await nextTick()
    expect(
      wrapper.find('[data-testid="check-editor-question-add-option"]').attributes('disabled'),
    ).toBeDefined()
    vmOf(wrapper).addOption(question)
    expect(question.options).toHaveLength(MAX_CHOICE_OPTIONS)

    const built = buildTypedJudgeConfig(typedDraft(wrapper))
    expect((built.questions as Record<string, unknown>[])[0].passing_keys).toEqual(['k0'])
  })

  it('edits a score question, including level add/remove and the cap', async () => {
    const wrapper = mountView()
    await flush()

    await chooseOption(wrapper, 'check-editor-question-type', 'score')
    expect(wrapper.findAll('[data-testid="check-editor-question-level-score"]')).toHaveLength(2)

    const scores = wrapper.findAll('[data-testid="check-editor-question-level-score"]')
    await scores[0].setValue('0')
    await scores[1].setValue('2')
    const descriptions = wrapper.findAll('[data-testid="check-editor-question-level-description"]')
    await descriptions[0].setValue('Bad')
    await descriptions[1].setValue('Good')
    await wrapper.find('[data-testid="check-editor-question-pass-from"]').setValue('2')

    await wrapper.find('[data-testid="check-editor-question-add-level"]').trigger('click')
    await nextTick()
    expect(wrapper.findAll('[data-testid="check-editor-question-level-score"]')).toHaveLength(3)
    await wrapper.findAll('[data-testid="check-editor-question-remove-level"]')[2].trigger('click')
    await nextTick()
    expect(wrapper.findAll('[data-testid="check-editor-question-level-score"]')).toHaveLength(2)

    const question = typedDraft(wrapper).questions[0]
    question.levels = Array.from({ length: MAX_SCORE_LEVELS }, (_, index) => ({
      score: String(index),
      description: '',
    }))
    await nextTick()
    expect(
      wrapper.find('[data-testid="check-editor-question-add-level"]').attributes('disabled'),
    ).toBeDefined()
    vmOf(wrapper).addLevel(question)
    expect(question.levels).toHaveLength(MAX_SCORE_LEVELS)
  })

  it('ignores an unknown question type', async () => {
    const wrapper = mountView()
    await flush()
    vmOf(wrapper).setQuestionType(typedDraft(wrapper).questions[0], 'bogus')
    expect(typedDraft(wrapper).questions[0].type).toBe('noul')
  })

  it('migrates a legacy config without a field to the default judged field', async () => {
    checksList = [checkItem({ check_type: 'model_judge', config_json: { instructions: 'Legacy' } })]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')

    // Legacy mode suppresses the client-error list.
    expect(wrapper.find('[data-testid="check-editor-client-errors"]').exists()).toBe(false)
    await wrapper.find('[data-testid="check-editor-migrate-legacy"]').trigger('click')
    await nextTick()
    expect(typedDraft(wrapper).field).toBe('output')
  })

  it('shows an inline error when model backends fail to load', async () => {
    installRouter({ modelBackends: () => ({ data: undefined, error: { status: 500, detail: 'down' } }) })
    const wrapper = mountView()
    await flush()
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Failed to load model backends.')
  })

  it('treats a thrown model-backend request as non-fatal', async () => {
    installRouter({
      modelBackends: () => {
        throw new Error('network down')
      },
    })
    const wrapper = mountView()
    await flush()
    expect(wrapper.text()).toContain('Failed to load model backends.')
    expect(wrapper.find('[data-testid="check-editor-backing-kind"]').exists()).toBe(true)
  })

  it('tolerates a model-backend response with no payload', async () => {
    installRouter({ modelBackends: () => ({ data: undefined, error: undefined }) })
    const wrapper = mountView()
    await flush()
    expect(wrapper.text()).toContain('No model backends are configured')
  })

  it('surfaces a non-judge write failure in the generic form error', async () => {
    apiPost.mockResolvedValueOnce({
      data: undefined,
      error: {
        type: 'urn:problem:modulo:internal_error',
        title: 'Internal Error',
        status: 500,
        detail: 'boom',
      },
    })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Generic failure')
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(vmOf(wrapper).formError).toBe('boom')
    expect(wrapper.find('[data-testid="check-editor-server-error"]').exists()).toBe(false)
  })

  it('surfaces a coded non-judge failure in the generic form error', async () => {
    apiPost.mockResolvedValueOnce({
      data: undefined,
      error: {
        type: 'urn:problem:modulo:not_found',
        title: 'Not Found',
        status: 404,
        detail: 'pipeline missing',
        code: 'pipeline_not_found',
      },
    })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Coded failure')
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(vmOf(wrapper).formError).toBe('pipeline missing')
    expect(wrapper.find('[data-testid="check-editor-server-error"]').exists()).toBe(false)
  })

  it('renders an unrecognised judge code with the generic heading', async () => {
    apiPost.mockResolvedValueOnce({
      data: undefined,
      error: {
        type: 'urn:problem:modulo:validation_error',
        title: 'Validation Error',
        status: 422,
        detail: 'a future judge rule failed',
        code: 'judge_future_code',
      },
    })
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Future code')
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    const serverError = wrapper.find('[data-testid="check-editor-server-error"]')
    expect(serverError.exists()).toBe(true)
    expect(serverError.text()).toContain('The server rejected this judge configuration.')
    expect(serverError.text()).toContain('a future judge rule failed')
  })

  it('surfaces a failed update on the edit path inline', async () => {
    checksList = [
      checkItem({ id: 'check-typed', check_type: 'model_judge', config_json: TYPED_CONFIG }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-typed')

    apiPut.mockResolvedValueOnce({
      data: undefined,
      error: {
        type: 'urn:problem:modulo:validation_error',
        title: 'Validation Error',
        status: 422,
        detail: 'bad config',
        code: 'judge_config_invalid',
      },
    })
    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(wrapper.find('[data-testid="check-editor-server-error"]').text()).toContain('bad config')
  })

  it('renders the backend-composed judge display and edits a typed definition', async () => {
    checksList = [
      checkItem({
        id: 'check-typed',
        name: 'Typed',
        check_type: 'model_judge',
        config_json: TYPED_CONFIG,
        judge: { display: 'Typed questions — Jev (System One model)' },
      }),
      checkItem({ id: 'check-plain', name: 'Plain', check_type: 'regex' }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()

    expect(wrapper.find('[data-testid="check-editor-judge-display"]').text()).toBe(
      'Typed questions — Jev (System One model)',
    )

    await openEditor(wrapper, 'check-typed')
    expect(typedDraft(wrapper).field).toBe('output')
    expect(
      (wrapper.find('[data-testid="check-editor-question-id"]').element as HTMLInputElement).value,
    ).toBe('verdict')
  })

  it('falls back to regex for a deterministic check type the builder does not offer', async () => {
    checksList = [checkItem({ check_type: 'human_set', config_json: { items: [] } })]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-1')
    expect(vmOf(wrapper).deterministicType).toBe('regex')
  })

  it('has no backing preview when the mechanism is deterministic', async () => {
    const wrapper = mountView()
    await flush()
    await chooseOption(wrapper, 'check-editor-check-type', 'deterministic')
    expect(vmOf(wrapper).backingPreview).toBe('')
  })

  it('seeds the deterministic draft from the check being edited without leaking it', async () => {
    checksList = [
      checkItem({ id: 'check-regex', check_type: 'regex', config_json: { pattern: 'from-server' } }),
      checkItem({ id: 'check-typed', check_type: 'model_judge', config_json: TYPED_CONFIG }),
    ]
    const wrapper = mountView()
    await flush()
    await selectPipeline(wrapper)
    await flush()
    await openEditor(wrapper, 'check-regex')
    const vm = vmOf(wrapper)
    expect(vm.form.config_json).toContain('from-server')

    // Leaving the check and opening another must reset the per-type drafts, so
    // the previous check's authored JSON can never reappear in a later edit.
    await chooseOption(wrapper, 'check-editor-check-type', 'typed_questions')
    await openEditor(wrapper, 'check-typed')
    await chooseOption(wrapper, 'check-editor-check-type', 'deterministic')
    expect(vm.form.config_json).not.toContain('from-server')
  })
})
