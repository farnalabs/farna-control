import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import ModelBackendFormFields from '../../components/model-backends/ModelBackendFormFields.vue'
import AppSelect from '../../components/shared/AppSelect.vue'
import Input from '../../components/ui/Input.vue'
import Textarea from '../../components/ui/Textarea.vue'
import type {
  ModelBackendFormMode,
  ModelBackendFormState,
  ProviderOption,
} from '../../composables/useModelBackendForm'

const providerOptions: ProviderOption[] = [
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'openai', label: 'OpenAI' },
]

function formData(over: Partial<ModelBackendFormState> = {}): ModelBackendFormState {
  return {
    name: '',
    display_name: '',
    provider: 'openai',
    model_id: '',
    api_key: '',
    base_url: '',
    allow_insecure_http: false,
    default_params: '',
    visibility: 'org',
    ...over,
  }
}

interface FieldsProps {
  formData: ModelBackendFormState
  mode: ModelBackendFormMode
  providerOptions: ProviderOption[]
  showBaseUrl: boolean
  compact?: boolean
  summary?: string | null
  collapsed?: boolean
  nameTestid?: string
  displayNameTestid?: string
  providerTestid?: string
  modelIdTestid?: string
  baseUrlTestid?: string
  apiKeyTestid?: string
  defaultParamsTestid?: string
  visibilityTestid?: string
  apiKeyRevealTestid?: string
  changeTestid?: string
}

function mountFields(over: Partial<FieldsProps> = {}) {
  return mount(ModelBackendFormFields, {
    props: {
      formData: formData(),
      mode: 'create',
      providerOptions,
      showBaseUrl: false,
      nameTestid: 'fields-name',
      displayNameTestid: 'fields-display-name',
      providerTestid: 'fields-provider',
      modelIdTestid: 'fields-model-id',
      baseUrlTestid: 'fields-base-url',
      apiKeyTestid: 'fields-api-key',
      defaultParamsTestid: 'fields-params',
      visibilityTestid: 'fields-visibility',
      ...over,
    },
  })
}

describe('ModelBackendFormFields', () => {
  it('renders the api key as a password with autocomplete off and reveals it only from the reveal control', async () => {
    const wrapper = mountFields()
    const input = () => wrapper.find('[data-testid="fields-api-key"]')

    expect((input().element as HTMLInputElement).type).toBe('password')
    expect((input().element as HTMLInputElement).autocomplete).toBe('off')

    const reveal = wrapper.find('[data-testid="model-backend-api-key-reveal"]')
    expect(reveal.exists()).toBe(true)
    await reveal.trigger('click')

    expect((input().element as HTMLInputElement).type).toBe('text')
    expect(reveal.attributes('aria-pressed')).toBe('true')
    expect(reveal.text()).toBe('Hide key')
  })

  it('emits only the changed field, so the api key is never bundled into another patch', async () => {
    const wrapper = mountFields()
    await wrapper.find('[data-testid="fields-name"]').setValue('my-backend')
    await wrapper.find('[data-testid="fields-model-id"]').setValue('gpt-4o')

    expect(wrapper.emitted('update')).toEqual([[{ name: 'my-backend' }], [{ model_id: 'gpt-4o' }]])
  })

  it('emits the provider and visibility selections from their controls', async () => {
    const wrapper = mountFields()
    const selects = wrapper.findAllComponents(AppSelect)
    expect(selects.length).toBe(2)

    selects[0].vm.$emit('update:modelValue', 'anthropic')
    selects[1].vm.$emit('update:modelValue', 'private')

    expect(wrapper.emitted('update')).toEqual([[{ provider: 'anthropic' }], [{ visibility: 'private' }]])
  })

  it('coerces a cleared control value to an empty string rather than the literal null', async () => {
    const wrapper = mountFields({ showBaseUrl: true })

    for (const input of wrapper.findAllComponents(Input)) {
      input.vm.$emit('update:modelValue', null)
    }
    for (const textarea of wrapper.findAllComponents(Textarea)) {
      textarea.vm.$emit('update:modelValue', null)
    }
    for (const select of wrapper.findAllComponents(AppSelect)) {
      select.vm.$emit('update:modelValue', null)
    }

    const patches = wrapper.emitted('update') as Array<[Record<string, unknown>]>
    const merged = Object.assign({}, ...patches.map(([patch]) => patch))
    expect(merged).toMatchObject({
      name: '',
      display_name: '',
      provider: '',
      model_id: '',
      base_url: '',
      api_key: '',
      default_params: '',
      visibility: '',
    })
  })

  it('offers the provider control only while creating, because a provider is immutable on update', () => {
    expect(mountFields({ mode: 'create' }).find('[data-testid="fields-provider"]').exists()).toBe(true)
    expect(mountFields({ mode: 'edit' }).find('[data-testid="fields-provider"]').exists()).toBe(false)
  })

  it('relabels the api key for an edit so a blank value keeps the stored credential', () => {
    const wrapper = mountFields({ mode: 'edit' })
    expect(wrapper.text()).toContain('API Key (leave blank to keep existing)')
    expect(wrapper.find('[data-testid="fields-api-key"]').attributes('placeholder')).toBe(
      'Enter new key to replace',
    )
  })

  it('renders the base url and plain-http opt-in only for a provider that can apply them', () => {
    expect(mountFields({ showBaseUrl: false }).find('[data-testid="fields-base-url"]').exists()).toBe(false)

    const wrapper = mountFields({ showBaseUrl: true })
    expect(wrapper.find('[data-testid="fields-base-url"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Allow plain HTTP')
  })

  it('collapses to a one-line summary with a Change control when compact and a backend exists', async () => {
    const wrapper = mountFields({ compact: true, summary: 'OpenAI · gpt-4o', collapsed: true })

    expect(wrapper.text()).toContain('OpenAI · gpt-4o')
    expect(wrapper.find('[data-testid="fields-name"]').exists()).toBe(false)

    const change = wrapper.find('[data-testid="model-backend-change"]')
    expect(change.exists()).toBe(true)
    await change.trigger('click')
    expect(wrapper.emitted('update:collapsed')).toEqual([[false]])
  })

  it('starts expanded when there is no existing backend, even if collapsed was requested', () => {
    const wrapper = mountFields({ compact: true, summary: null, collapsed: true })
    expect(wrapper.find('[data-testid="fields-name"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('Change')
  })

  it('renders every field expanded when compact mode is off', () => {
    const wrapper = mountFields({ summary: 'OpenAI · gpt-4o', collapsed: true })
    expect(wrapper.find('[data-testid="fields-name"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="fields-visibility"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="fields-params"]').exists()).toBe(true)
  })

  it('gives every field control an explicit accessible name so assistive tech announces it', () => {
    const wrapper = mountFields({ showBaseUrl: true })
    const labelled: Array<[testid: string, name: string]> = [
      ['fields-name', 'Name'],
      ['fields-display-name', 'Display Name'],
      ['fields-model-id', 'Model ID'],
      ['fields-base-url', 'Base URL'],
      ['fields-api-key', 'API Key'],
      ['fields-params', 'Default Params (JSON)'],
    ]
    for (const [testid, name] of labelled) {
      expect(wrapper.find(`[data-testid="${testid}"]`).attributes('aria-label')).toBe(name)
    }
  })

  it('gives the edit-mode api key control the leave-blank accessible name', () => {
    const wrapper = mountFields({ mode: 'edit' })
    expect(wrapper.find('[data-testid="fields-api-key"]').attributes('aria-label')).toBe(
      'API Key (leave blank to keep existing)',
    )
  })
})
