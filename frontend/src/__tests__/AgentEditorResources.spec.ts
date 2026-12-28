import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { useRoute } from 'vue-router'

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
    PATCH: vi.fn(),
  },
}))

import AgentEditorView from '../views/AgentEditorView.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import { api } from '../lib/api/client'
import { initialAgentForm } from '../lib/agentEditorForm'
import {
  agentCreateBody,
  agentUpdateBody,
  createPreservedSettings,
  type AgentEditorPayloadContext,
} from '../lib/agentEditorPayloads'

const apiGET = api.GET as ReturnType<typeof vi.fn>
const apiPOST = api.POST as ReturnType<typeof vi.fn>
const apiPATCH = api.PATCH as ReturnType<typeof vi.fn>
const route = (useRoute as unknown as () => {
  name: string | null
  params: Record<string, string>
  query: Record<string, string>
})()
const VERSION_URL = '/api/v1/agents/{agent_id}/versions'
const VERSION_PATCH_URL = '/api/v1/agents/{agent_id}/versions/{version_id}'
const PREVIEW_URL = '/api/v1/agents/{agent_id}/versions/{version_id}/preview'

function selectByTestId(wrapper: VueWrapper, testid: string) {
  const target = wrapper.find(`[data-testid="${testid}"]`)
  expect(target.exists(), `${testid} must render`).toBe(true)
  const matches = wrapper.findAllComponents(AppSelect).filter((candidate) => {
    const el = candidate.element as HTMLElement
    return el === target.element || el.contains(target.element) || target.element.contains(el)
  })
  expect(matches.length, `${testid} must be one AppSelect`).toBe(1)
  return matches[0]
}

async function choose(wrapper: VueWrapper, testid: string, value: string) {
  selectByTestId(wrapper, testid).vm.$emit('update:modelValue', value)
  await nextTick()
}

function optionValues(wrapper: VueWrapper, testid: string): string[] {
  const options = (selectByTestId(wrapper, testid).props('options') as Array<{ value: unknown }> | undefined) ?? []
  return options.map((option) => String(option.value))
}

function optionLabels(wrapper: VueWrapper, testid: string): string[] {
  const options = (selectByTestId(wrapper, testid).props('options') as Array<{ label: unknown }> | undefined) ?? []
  return options.map((option) => String(option.label))
}

function selectedValue(wrapper: VueWrapper, testid: string): string {
  return String(selectByTestId(wrapper, testid).props('modelValue') ?? '')
}



const previewPayload = {
  resolved_digest: 'resolved-digest',
  bundle_digest: 'bundle-digest',
  resolved_json: {
    harness: 'opencodev1',
    model: { modelClass: 'builder', modelId: 'gpt-test' },
    roleSnippets: [
      {
        targetKey: 'role-base',
        slug: 'base-role',
        name: 'Base Role',
        body: 'Base body <img src=x onerror=alert(1)>',
        origin: 'parent',
      },
    ],
    guidanceSnippets: [],
    files: [{ path: 'skill/review/SKILL.md', content: 'Base file', origin: 'parent', sha256: 'f'.repeat(64) }],
    mcpServers: [
      { mcpServerId: 'mcp-1', transport: 'http', toolsHash: 'a'.repeat(64), allowedTools: ['read'], origin: 'parent' },
    ],
    secretRefs: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', origin: 'parent' }],
    permissions: { read: 'ask' },
    requiredEnvironmentCapabilities: ['harness:opencodev1'],
  },
  provenance: {
    version: { versionId: 'draft-1', versionNo: 2 },
    parent: { versionId: 'parent-v1', chain: ['parent-v1'], depth: 1 },
    snippet: [{ field: 'role', targetKey: 'role-base', origin: 'parent' }],
    permission: [{ targetKey: 'read', value: 'ask', origin: 'parent' }],
    capability: [{ targetKey: 'harness:opencodev1', origin: 'parent' }],
    override: [],
    removed: [],
  },
}

function draftVersion(overrides: Record<string, unknown> = {}) {
  return {
    id: 'draft-1',
    version_no: 2,
    status: 'draft',
    kind: 'harness',
    parent_version_id: 'parent-v1',
    parent_version_no: 1,
    harness: 'opencodev1',
    model_class: 'builder',
    prompt_template: 'Draft prompt',
    model_backend_id: 'mb-1',
    input_schema_id: 'schema-1',
    output_schema_id: 'schema-1',
    required_environment_capabilities: ['harness:opencodev1'],
    agent_commands: null,
    permissions_json: { read: 'ask' },
    snippets: [{ snippet_version_id: 'sv-1', mode: 'include', target_key: 'role-base', ordinal: 0 }],
    files: [{ path: 'skill/review/SKILL.md', mode: 'include', content: 'Base file', sha256: null }],
    mcp_servers: [{ mcp_server_id: 'mcp-1', mode: 'include', tools_hash: 'a'.repeat(64), allowed_tools: ['read'] }],
    secret_refs: [{ env_var: 'API_KEY', mode: 'include', secret_key: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api' }],
    ...overrides,
  }
}

function seedDraftEdit(
  permissions: string[],
  versions: Record<string, unknown>[] = [draftVersion()],
  preview: Record<string, unknown> = previewPayload,
  currentVersionId = 'draft-1',
) {
  apiGET.mockImplementation((url: string) => {
    if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions }, error: undefined })
    if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
    if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
    if (url === '/api/v1/agents/{agent_id}') {
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Child Agent',
          description: 'Child desc',
          kind: 'harness',
          slug: 'child-agent',
          prompt_template: 'Legacy',
          model_backend_id: 'mb-1',
          input_schema_id: 'schema-1',
          output_schema_id: 'schema-1',
          current_version_id: currentVersionId,
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    }
    if (url === VERSION_URL) return Promise.resolve({ data: { items: versions }, error: undefined })
    if (url === PREVIEW_URL) return Promise.resolve({ data: preview, error: undefined })
    if (url === '/api/v1/snippets') {
      return Promise.resolve({
        data: { items: [{ id: 's1', name: 'Guide', slug: 'guide', kind: 'guidance', latest_version: { id: 'sv-2', version_no: 2 } }] },
        error: undefined,
      })
    }
    if (url === '/api/v1/snippets/{snippet_id}/versions') {
      return Promise.resolve({ data: { items: [{ id: 'sv-2', version_no: 2, body: 'Guide body' }] }, error: undefined })
    }
    if (url === '/api/v1/mcp-servers') {
      return Promise.resolve({
        data: {
          items: [
            { id: 'mcp-1', name: 'Approved One', transport: 'http', approval_status: 'approved', tools_hash: 'a'.repeat(64), tools_json: [{ name: 'read' }] },
            { id: 'mcp-2', name: 'Approved Two', transport: 'stdio', approval_status: 'approved', tools_hash: 'b'.repeat(64), tools_json: [] },
          ],
        },
        error: undefined,
      })
    }
    return Promise.resolve({ data: { items: [] }, error: undefined })
  })
  apiPATCH.mockImplementation((url: string) => {
    if (url === VERSION_PATCH_URL) return Promise.resolve({ data: { id: 'draft-1' }, error: undefined })
    return Promise.resolve({ data: {}, error: undefined })
  })
  apiPOST.mockResolvedValue({ data: { id: 'draft-new', version_no: 4, status: 'draft', kind: 'harness' }, error: undefined })
}

async function mountEdit() {
  const wrapper = mount(AgentEditorView, { global: { plugins: [createPinia()] } })
  await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
  await flushPromises()
  await nextTick()
  return wrapper
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.clearAllMocks()
  route.name = 'agent-edit'
  route.params = { id: 'agent-1' }
  route.query = {}
})

describe('AgentEditorView resource editors and inheritance', () => {
  it('renders the resolved preview and inheritance lists with escaped content', async () => {
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'])
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-summary"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-inheritance-based-on"]').text()).toContain('v1')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('role-base')
    expect(wrapper.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('resolved-digest')
    expect(wrapper.find('[data-testid="agent-resolved-preview-bundle-digest"]').text()).toBe('bundle-digest')
    const previewText = wrapper.find('[data-testid="agent-resolved-preview-role-list"]')
    expect(previewText.text()).toContain('<img src=x onerror=alert(1)>')
    expect(previewText.element.querySelector('img')).toBeNull()
    expect(wrapper.find('[data-testid="agent-secret-editor-read-only"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('saves snippet file MCP secret and permission operations with their modes and keys', async () => {
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'])
    const wrapper = await mountEdit()

    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    await choose(wrapper, 'agent-snippet-editor-version', 'sv-2')
    await nextTick()
    await wrapper.find('[data-testid="agent-snippet-editor-add"]').trigger('click')

    await wrapper.find('[data-testid="agent-file-editor-path"]').setValue('command/check.md')
    await wrapper.find('[data-testid="agent-file-editor-content"]').setValue('Check this')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')

    await choose(wrapper, 'agent-mcp-editor-server', 'mcp-2')
    await nextTick()
    await wrapper.find('[data-testid="agent-mcp-editor-add"]').trigger('click')

    await wrapper.find('[data-testid="agent-secret-editor-env-var"]').setValue('NEW_KEY')
    await wrapper.find('[data-testid="agent-secret-editor-reference"]').setValue('secretref://NEW_KEY')
    await wrapper.find('[data-testid="agent-secret-editor-purpose"]').setValue('review model')
    await wrapper.find('[data-testid="agent-secret-editor-add"]').trigger('click')

    await choose(wrapper, 'agent-permission-write', 'deny')
    await nextTick()

    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    const body = patch?.[1].body as Record<string, unknown>
    expect(body.parent_version_id).toBe('parent-v1')
    expect(body.snippets).toEqual([
      { mode: 'include', target_key: 'role-base', snippet_version_id: 'sv-1', ordinal: 0 },
      { mode: 'include', target_key: 'guide', snippet_version_id: 'sv-2', ordinal: 1 },
    ])
    expect(body.files).toEqual([
      { path: 'skill/review/SKILL.md', mode: 'include', content: 'Base file', sha256: null },
      { path: 'command/check.md', mode: 'include', content: 'Check this', sha256: null },
    ])
    expect(body.mcp_servers).toEqual([
      { mcp_server_id: 'mcp-1', mode: 'include', tools_hash: 'a'.repeat(64), allowed_tools: ['read'] },
      { mcp_server_id: 'mcp-2', mode: 'include', tools_hash: 'b'.repeat(64), allowed_tools: null },
    ])
    expect(body.secret_refs).toEqual([
      { env_var: 'API_KEY', mode: 'include', secret_key: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api' },
      { env_var: 'NEW_KEY', mode: 'include', secret_key: 'secretref://NEW_KEY', purpose: 'review model' },
    ])
    expect(body.permissions_json).toEqual({ read: 'ask', write: 'deny' })
    wrapper.unmount()
  })

  it('edits a wildcard permission from an existing draft and saves only the wildcard key', async () => {
    seedDraftEdit(['agent.update'], [draftVersion({ permissions_json: { '*': 'ask' } })])
    const wrapper = await mountEdit()
    expect(selectedValue(wrapper, 'agent-permission-wildcard')).toBe('ask')
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').exists()).toBe(false)
    await choose(wrapper, 'agent-permission-wildcard', 'allow')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').text()).toContain('cannot be widened')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(apiPATCH).not.toHaveBeenCalled()
    await choose(wrapper, 'agent-permission-wildcard', 'deny')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').exists()).toBe(false)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    const body = patch?.[1].body as Record<string, unknown>
    expect(body.permissions_json).toEqual({ '*': 'deny' })
    wrapper.unmount()
  })

  it('rejects a removed wildcard and accepts a wildcard without inherited permissions', async () => {
    seedDraftEdit(['agent.update'], [draftVersion({ permissions_json: { '*': null } })])
    const removed = await mountEdit()
    expect(removed.find('[data-testid="agent-editor-resource-error"]').text()).toContain('cannot be removed')
    removed.unmount()

    const noInheritedPreview = {
      ...previewPayload,
      resolved_json: { ...previewPayload.resolved_json, permissions: {} },
      provenance: { ...previewPayload.provenance, permission: [] },
    }
    seedDraftEdit(['agent.update'], [draftVersion({ permissions_json: { '*': 'allow' } })], noInheritedPreview)
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps secret references read-only and omits them from the payload without secret.use', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'])
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-secret-editor-read-only"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-secret-editor-add"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-secret-editor-local-list"]').text()).toContain('\u2022\u2022\u2022\u2022\u2022\u2022')
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    const body = patch?.[1].body as Record<string, unknown>
    expect('secret_refs' in body).toBe(false)
    wrapper.unmount()
  })

  it('blocks save when a file operation loses its content', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'])
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-file-editor-local-content-0"]').setValue('   ')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').text()).toContain('Enter the file content')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(apiPATCH).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('Enter the file content')
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await nextTick()
    expect(apiPOST).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows a newer parent version and rebases only through the explicit action', async () => {
    const versions = [
      draftVersion({ id: 'draft-1', version_no: 3, parent_version_id: 'ver-1', parent_version_no: 1 }),
      { ...draftVersion(), id: 'ver-2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null },
      { ...draftVersion(), id: 'ver-1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null },
    ]
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], versions)
    const wrapper = await mountEdit()
    const notice = wrapper.find('[data-testid="agent-inheritance-parent-newer"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('v2')
    expect(apiPOST).not.toHaveBeenCalled()
    await wrapper.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    const body = patch?.[1].body as Record<string, unknown>
    expect(body.parent_version_id).toBe('ver-2')
    expect('secret_refs' in body).toBe(false)
    expect(JSON.stringify(body)).not.toContain('\u2022')
    expect(apiPOST).not.toHaveBeenCalled()
    expect(apiPATCH.mock.calls.some((call) => call[0] === '/api/v1/agents/{agent_id}')).toBe(false)
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-inheritance-notice"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-inheritance-notice"]').text()).toContain('v2')
    wrapper.unmount()
  })

  it('loads a cross-agent parent directly with cursor pagination and shows its name', async () => {
    const draft = draftVersion({
      id: 'draft-1',
      version_no: 2,
      parent_version_id: 'source-v1',
      parent_version_no: 1,
      parent_agent_id: 'source-agent',
      parent_agent_name: 'Base Agent',
    })
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string }; query?: { cursor?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update', 'agent.publish', 'secret.use'] } })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] } })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents/{agent_id}') {
        return Promise.resolve({
          data: { id: 'agent-1', name: 'Child Agent', description: 'D', kind: 'harness', slug: 'child', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true },
        })
      }
      if (url === VERSION_URL) {
        if (init?.params?.path?.agent_id === 'source-agent') {
          if (init?.params?.query?.cursor === 'cursor-2') {
            return Promise.resolve({ data: { items: [{ ...draftVersion(), id: 'source-v2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null }], has_more: false } })
          }
          return Promise.resolve({ data: { items: [{ ...draftVersion(), id: 'source-v1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null }], has_more: true, next_cursor: 'cursor-2' } })
        }
        return Promise.resolve({ data: { items: [draft], has_more: false } })
      }
      if (url === PREVIEW_URL) return Promise.resolve({ data: previewPayload })
      if (url === '/api/v1/snippets') return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    apiPATCH.mockImplementation((url: string) => {
      if (url === VERSION_PATCH_URL) return Promise.resolve({ data: { id: 'draft-1' } })
      return Promise.resolve({ data: {} })
    })
    const wrapper = await mountEdit()
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-based-on"]').text()).toContain('Base Agent v1')
    const notice = wrapper.find('[data-testid="agent-inheritance-parent-newer"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('v2')
    const sourceCalls = apiGET.mock.calls.filter(
      (call) => call[0] === VERSION_URL && (call[1] as { params?: { path?: { agent_id?: string } } })?.params?.path?.agent_id === 'source-agent',
    )
    expect(sourceCalls.length).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })

  it('discovers a legacy cross-agent parent through the check action', async () => {
    const draft = draftVersion({ parent_version_id: 'source-v1', parent_version_no: 1 })
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update', 'agent.publish', 'secret.use'] } })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] } })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents/{agent_id}') {
        return Promise.resolve({ data: { id: 'agent-1', name: 'Child Agent', description: 'D', kind: 'harness', slug: 'child', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true } })
      }
      if (url === '/api/v1/agents') {
        return Promise.resolve({ data: { items: [{ id: 'source-agent', name: 'Base Agent' }] } })
      }
      if (url === VERSION_URL) {
        if (init?.params?.path?.agent_id === 'source-agent') {
          return Promise.resolve({
            data: {
              items: [
                { ...draftVersion(), id: 'source-v1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null },
                { ...draftVersion(), id: 'source-v2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null },
              ],
              has_more: false,
            },
          })
        }
        return Promise.resolve({ data: { items: [draft], has_more: false } })
      }
      if (url === PREVIEW_URL) return Promise.resolve({ data: previewPayload })
      if (url === '/api/v1/snippets') return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    apiPATCH.mockResolvedValue({ data: { id: 'draft-1' } })
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-check-parent"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-based-on"]').text()).toContain('Base Agent v1')
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('v2')
    wrapper.unmount()
  })

  it('skips legacy parent candidates that fail or lack the pinned version', async () => {
    const draft = draftVersion({ parent_version_id: 'source-v1', parent_version_no: 1 })
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update', 'agent.publish', 'secret.use'] } })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] } })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents/{agent_id}') {
        return Promise.resolve({ data: { id: 'agent-1', name: 'Child Agent', description: 'D', kind: 'harness', slug: 'child', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true } })
      }
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'broken-agent', name: 'Broken Agent' },
              { id: 'missing-agent', name: 'Missing Agent' },
              { id: 'source-agent', name: 'Base Agent' },
            ],
          },
        })
      }
      if (url === VERSION_URL) {
        if (init?.params?.path?.agent_id === 'broken-agent') {
          return Promise.resolve({ data: undefined, error: { detail: 'versions unavailable' } })
        }
        if (init?.params?.path?.agent_id === 'missing-agent') {
          return Promise.resolve({
            data: {
              items: [{ ...draftVersion(), id: 'other-v1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null }],
              has_more: false,
            },
          })
        }
        if (init?.params?.path?.agent_id === 'source-agent') {
          return Promise.resolve({
            data: {
              items: [
                { ...draftVersion(), id: 'source-v1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null },
                { ...draftVersion(), id: 'source-v2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null },
              ],
              has_more: false,
            },
          })
        }
        return Promise.resolve({ data: { items: [draft], has_more: false } })
      }
      if (url === PREVIEW_URL) return Promise.resolve({ data: previewPayload })
      if (url === '/api/v1/snippets') return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    apiPATCH.mockResolvedValue({ data: { id: 'draft-1' } })
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-based-on"]').text()).toContain('Base Agent v1')
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('v2')
    wrapper.unmount()
  })

  it('announces parent lookup errors assertively', async () => {
    const draft = draftVersion({
      parent_version_id: 'source-v1',
      parent_version_no: 1,
      parent_agent_id: 'source-agent',
      parent_agent_name: 'Base Agent',
    })
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update', 'agent.publish', 'secret.use'] } })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] } })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents/{agent_id}') {
        return Promise.resolve({ data: { id: 'agent-1', name: 'Child Agent', description: 'D', kind: 'harness', slug: 'child', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true } })
      }
      if (url === VERSION_URL) {
        if (init?.params?.path?.agent_id === 'source-agent') {
          return Promise.resolve({ data: undefined, error: { detail: 'parent versions unavailable' } })
        }
        return Promise.resolve({ data: { items: [draft], has_more: false } })
      }
      if (url === PREVIEW_URL) return Promise.resolve({ data: previewPayload })
      if (url === '/api/v1/snippets') return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    const wrapper = await mountEdit()
    await flushPromises()
    const message = wrapper.find('[data-testid="agent-inheritance-check-message"]')
    expect(message.text()).toContain('parent versions unavailable')
    expect(message.attributes('aria-live')).toBe('assertive')
    expect(message.attributes('role')).toBe('alert')
    wrapper.unmount()
  })

  it('normalises a published current version preview as the next version base', async () => {
    const current = draftVersion({
      id: 'draft-1',
      version_no: 2,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
    })
    seedDraftEdit(['agent.update', 'agent.publish'], [current], previewPayload, 'draft-1')
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('role-base')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('skill/review/SKILL.md')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('mcp-1')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('API_KEY')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('harness:opencodev1')
    const callsBefore = apiGET.mock.calls.length
    await wrapper.find('[data-testid="agent-resolved-preview-refresh"]').trigger('click')
    await flushPromises()
    expect(apiGET.mock.calls.length).toBeGreaterThan(callsBefore)
    wrapper.unmount()
  })

  it('normalises a sparse base preview without optional resource arrays', async () => {
    const current = draftVersion({
      id: 'draft-1',
      version_no: 1,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
    })
    seedDraftEdit(
      ['agent.update'],
      [current],
      {
        resolved_digest: 'sparse-digest',
        resolved_json: { permissions: { read: 'allow' }, requiredEnvironmentCapabilities: ['docker'] },
        provenance: {
          permission: [{ targetKey: 'read', origin: 'override' }],
          capability: [{ targetKey: 'docker', origin: 'version' }],
          snippet: [{ targetKey: 'role-x', origin: 'parent' }],
        },
      },
      'draft-1',
    )
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('read')
    expect(wrapper.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('sparse-digest')
    wrapper.unmount()
  })

  it('shows a preview error and recovers when refreshed', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'])
    const base = apiGET.getMockImplementation() as (url: string, init?: unknown) => Promise<unknown>
    let calls = 0
    apiGET.mockImplementation((url: string, init?: unknown) => {
      if (url === PREVIEW_URL) {
        calls += 1
        if (calls === 1) return Promise.resolve({ data: undefined, error: { detail: 'preview down' } })
      }
      return base(url, init)
    })
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-resolved-preview-error"]').text()).toContain('preview down')
    await wrapper.find('[data-testid="agent-resolved-preview-refresh"]').trigger('click')
    await flushPromises()
    expect(calls).toBeGreaterThanOrEqual(2)
    expect(wrapper.find('[data-testid="agent-resolved-preview-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('resolved-digest')
    wrapper.unmount()
  })

  it('surfaces snippet and MCP catalog load failures without blocking the form', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'])
    const base = apiGET.getMockImplementation() as (url: string, init?: unknown) => Promise<unknown>
    apiGET.mockImplementation((url: string, init?: unknown) => {
      if (url === '/api/v1/snippets') return Promise.resolve({ data: undefined, error: { detail: 'snippets down' } })
      if (url === '/api/v1/mcp-servers') return Promise.resolve({ data: undefined, error: { detail: 'mcp down' } })
      return base(url, init)
    })
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-editor-snippet-catalog-error"]').text()).toContain('snippets down')
    expect(wrapper.find('[data-testid="agent-editor-mcp-catalog-error"]').text()).toContain('mcp down')
    expect(wrapper.find('form').exists()).toBe(true)
    wrapper.unmount()
  })

  it('retries a failed parent lookup and reports the no-newer state', async () => {
    const draft = draftVersion({
      parent_version_id: 'source-v1',
      parent_version_no: 1,
      parent_agent_id: 'source-agent',
      parent_agent_name: 'Base Agent',
    })
    seedDraftEdit(['agent.update'], [draft])
    const base = apiGET.getMockImplementation() as (url: string, init?: { params?: { path?: { agent_id?: string } } }) => Promise<unknown>
    let failing = true
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        if (failing) return Promise.resolve({ data: undefined, error: { detail: 'lookup failed' } })
        return Promise.resolve({
          data: {
            items: [draftVersion({ id: 'source-v1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null })],
            has_more: false,
          },
        })
      }
      return base(url, init)
    })
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('lookup failed')
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').attributes('aria-live')).toBe('assertive')
    failing = false
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    const message = wrapper.find('[data-testid="agent-inheritance-check-message"]')
    expect(message.text()).toContain('No newer published parent version')
    expect(message.attributes('aria-live')).toBe('polite')
    expect(wrapper.find('[data-testid="agent-inheritance-check-parent"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('reports unresolved parents in the legacy scan when lookup fails', async () => {
    const draft = draftVersion({ parent_version_id: 'missing-parent', parent_version_no: 1 })
    seedDraftEdit(['agent.update'], [draft])
    const base = apiGET.getMockImplementation() as (url: string, init?: { params?: { path?: { agent_id?: string } } }) => Promise<unknown>
    let emptyList = false
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === '/api/v1/agents') {
        if (emptyList) return Promise.resolve({ data: { items: [], total: 0 } })
        return Promise.resolve({ data: { items: [{ id: 'other-agent', name: 'Other' }], total: 1 } })
      }
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'other-agent') {
        return Promise.resolve({ data: undefined, error: { detail: 'other versions down' } })
      }
      return base(url, init)
    })
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('could not be located')
    emptyList = true
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('could not be located')
    wrapper.unmount()
  })

  it('creates a new child version when rebasing a published version with no draft', async () => {
    const versions = [
      draftVersion({ id: 'ver-1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null, secret_refs: [] }),
      draftVersion({ id: 'ver-2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null, secret_refs: [] }),
    ]
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], versions, previewPayload, 'ver-1')
    apiPOST.mockResolvedValue({ data: { id: 'draft-new', version_no: 3, status: 'draft', kind: 'harness' }, error: undefined })
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('v2')
    await wrapper.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalled())
    const [url, options] = apiPOST.mock.calls[0]
    expect(url).toBe(VERSION_URL)
    const body = options.body as Record<string, unknown>
    expect(body.parent_version_id).toBe('ver-2')
    expect('secret_refs' in body).toBe(false)
    expect(wrapper.find('[data-testid="agent-inheritance-notice"]').text()).toContain('v2')
    wrapper.unmount()
  })

  it('surfaces rebase create errors and missing response ids', async () => {
    const versions = [
      draftVersion({ id: 'ver-1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null }),
      draftVersion({ id: 'ver-2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null }),
    ]
    seedDraftEdit(['agent.update', 'agent.publish'], versions, previewPayload, 'ver-1')
    apiPOST.mockResolvedValueOnce({ data: undefined, error: { detail: 'create failed' } })
    const first = await mountEdit()
    await first.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await flushPromises()
    expect(first.find('[data-testid="agent-editor-submit-error"]').text()).toContain('create failed')
    first.unmount()

    seedDraftEdit(['agent.update', 'agent.publish'], versions, previewPayload, 'ver-1')
    apiPOST.mockResolvedValueOnce({ data: {}, error: undefined })
    const second = await mountEdit()
    await second.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await flushPromises()
    expect(second.find('[data-testid="agent-editor-submit-error"]').text()).toContain('could not be saved')
    second.unmount()
  })

  it('surfaces a draft rebase patch failure', async () => {
    const versions = [
      draftVersion({ parent_version_id: 'ver-1', parent_version_no: 1, version_no: 3 }),
      draftVersion({ id: 'ver-2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null }),
      draftVersion({ id: 'ver-1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null }),
    ]
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], versions)
    apiPATCH.mockImplementation((url: string) => {
      if (url === VERSION_PATCH_URL) return Promise.resolve({ data: undefined, error: { detail: 'rebase failed' } })
      return Promise.resolve({ data: {}, error: undefined })
    })
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('rebase failed')
    wrapper.unmount()
  })

  it('rebases a new-agent source selection onto the newer parent and refreshes preview', async () => {
    route.name = 'agent-create'
    route.params = {}
    route.query = { start_from: 'existing' }
    const sourceV1 = draftVersion({
      id: 'source-v1',
      version_no: 1,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
      prompt_template: 'V1 prompt',
    })
    const sourceV2 = draftVersion({
      id: 'source-v2',
      version_no: 2,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
      prompt_template: 'V2 prompt',
    })
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string; version_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.publish'] } })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] } })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: {
            items: [
              {
                id: 'source-agent',
                name: 'Base Agent',
                description: 'Base desc',
                kind: 'harness',
                prompt_template: 'Base prompt',
                model_backend_id: 'mb-1',
                input_schema_id: 'schema-1',
                output_schema_id: 'schema-1',
              },
            ],
          },
        })
      }
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        return Promise.resolve({ data: { items: [sourceV1, sourceV2], has_more: false } })
      }
      if (url === PREVIEW_URL) return Promise.resolve({ data: previewPayload })
      if (url === '/api/v1/snippets' || url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    const wrapper = mount(AgentEditorView, { global: { plugins: [createPinia()] } })
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await flushPromises()
    await choose(wrapper, 'agent-editor-start-agent', 'source-agent')
    await vi.waitFor(() => expect(optionValues(wrapper, 'agent-editor-start-version')).toHaveLength(3))
    await choose(wrapper, 'agent-editor-start-version', 'source-v1')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('v2')
    const previewCalls = apiGET.mock.calls.filter((call) => call[0] === PREVIEW_URL).length
    await wrapper.find('[data-testid="agent-resolved-preview-refresh"]').trigger('click')
    await flushPromises()
    expect(apiGET.mock.calls.filter((call) => call[0] === PREVIEW_URL).length).toBeGreaterThan(previewCalls)
    await wrapper.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await flushPromises()
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('V2 prompt')
    expect(wrapper.find('[data-testid="agent-inheritance-notice"]').text()).toContain('v2')
    wrapper.unmount()
  })

  it('loads rows with missing modes and remove operations and saves remove payloads', async () => {
    const draft = draftVersion({
      snippets: [
        { snippet_version_id: 'sv-1', target_key: 'role-x' },
        { mode: 'remove', target_key: 'old-role' },
      ],
      files: [
        { path: 'skill/a/SKILL.md', content: 'A' },
        { path: 'skill/b/SKILL.md', mode: 'remove' },
      ],
      mcp_servers: [
        { mcp_server_id: 'mcp-1' },
        { mcp_server_id: 'mcp-2', mode: 'remove' },
      ],
      secret_refs: [
        { env_var: 'API_KEY', secret_key: '\u2022\u2022\u2022\u2022\u2022\u2022' },
        { env_var: 'OLD_KEY', mode: 'remove' },
      ],
    })
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], [draft])
    const wrapper = await mountEdit()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    const body = patch?.[1].body as Record<string, unknown>
    expect(body.snippets).toEqual([
      { mode: 'include', target_key: 'role-x', snippet_version_id: 'sv-1', ordinal: 0 },
      { mode: 'remove', target_key: 'old-role', snippet_version_id: null, ordinal: 1 },
    ])
    expect(body.files).toEqual([
      { path: 'skill/a/SKILL.md', mode: 'include', content: 'A', sha256: null },
      { path: 'skill/b/SKILL.md', mode: 'remove', content: null, sha256: null },
    ])
    expect(body.mcp_servers).toEqual([
      { mcp_server_id: 'mcp-1', mode: 'include', tools_hash: null, allowed_tools: null },
      { mcp_server_id: 'mcp-2', mode: 'remove', tools_hash: null, allowed_tools: null },
    ])
    expect(body.secret_refs).toEqual([
      { env_var: 'API_KEY', mode: 'include', secret_key: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: null },
      { env_var: 'OLD_KEY', mode: 'remove', secret_key: null, purpose: null },
    ])
    wrapper.unmount()
  })

  it('shows validation errors for duplicate snippets MCP servers and invalid secret references', async () => {
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], [
      draftVersion({
        snippets: [
          { snippet_version_id: 'sv-1', mode: 'include', target_key: 'dup', ordinal: 0 },
          { snippet_version_id: 'sv-2', mode: 'include', target_key: 'dup', ordinal: 1 },
        ],
      }),
    ])
    const snippets = await mountEdit()
    expect(snippets.find('[data-testid="agent-editor-resource-error"]').text()).toContain('already present')
    snippets.unmount()

    seedDraftEdit(['agent.update', 'agent.publish'], [
      draftVersion({
        mcp_servers: [
          { mcp_server_id: 'mcp-1', mode: 'include', tools_hash: null, allowed_tools: null },
          { mcp_server_id: 'mcp-1', mode: 'include', tools_hash: null, allowed_tools: null },
        ],
      }),
    ])
    const mcp = await mountEdit()
    expect(mcp.find('[data-testid="agent-editor-resource-error"]').text()).toContain('already has a local operation')
    mcp.unmount()

    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], [
      draftVersion({
        secret_refs: [{ env_var: 'API_KEY', mode: 'include', secret_key: 'literal-value', purpose: null }],
      }),
    ])
    const secret = await mountEdit()
    expect(secret.find('[data-testid="agent-editor-resource-error"]').text()).toContain('Enter a reference')
    secret.unmount()
  })

  it('shows validation errors for wildcard and widening permissions', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'], [
      draftVersion({ permissions_json: { '*': 'allow', read: 'deny' } }),
    ])
    const wildcard = await mountEdit()
    expect(wildcard.find('[data-testid="agent-editor-resource-error"]').text()).toContain('wildcard permission')
    wildcard.unmount()

    const denyPreview = {
      ...previewPayload,
      resolved_json: { ...previewPayload.resolved_json, permissions: { shell: 'deny' } },
      provenance: { ...previewPayload.provenance, permission: [{ targetKey: 'shell', value: 'deny', origin: 'parent' }] },
    }
    seedDraftEdit(['agent.update'], [draftVersion({ permissions_json: { shell: null } })], denyPreview)
    const removal = await mountEdit()
    expect(removal.find('[data-testid="agent-editor-resource-error"]').text()).toContain('cannot be widened')
    removal.unmount()

    const askPreview = {
      ...previewPayload,
      resolved_json: { ...previewPayload.resolved_json, permissions: { read: 'ask' } },
      provenance: { ...previewPayload.provenance, permission: [{ targetKey: 'read', value: 'ask', origin: 'parent' }] },
    }
    seedDraftEdit(['agent.update'], [draftVersion({ permissions_json: { read: 'allow' } })], askPreview)
    const widening = await mountEdit()
    expect(widening.find('[data-testid="agent-editor-resource-error"]').text()).toContain('cannot be widened')
    widening.unmount()
  })

  it('validates an overridden permission against the parent value, not the override itself', async () => {
    const overridePreview = {
      ...previewPayload,
      resolved_json: { ...previewPayload.resolved_json, permissions: { shell: 'deny' } },
      provenance: {
        ...previewPayload.provenance,
        permission: [{ targetKey: 'shell', value: 'deny', origin: 'override' }],
        override: [{ field: 'permission', targetKey: 'shell', value: 'deny', previousValue: 'allow' }],
      },
    }
    seedDraftEdit(
      ['agent.update'],
      [draftVersion({ permissions_json: { shell: 'deny' } })],
      overridePreview,
    )
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').exists()).toBe(false)
    expect(optionValues(wrapper, 'agent-permission-shell')).toEqual(['', 'allow', 'ask', 'deny', '__remove__'])
    wrapper.unmount()
  })

  it('keeps a persisted removal of an inherited allow selected and saveable', async () => {
    const removedPreview = {
      ...previewPayload,
      resolved_json: { ...previewPayload.resolved_json, permissions: {} },
      provenance: {
        ...previewPayload.provenance,
        permission: [],
        removed: [{ field: 'permission', targetKey: 'read', versionId: 'draft-1', previousVersionId: 'parent-v1' }],
      },
    }
    seedDraftEdit(
      ['agent.update'],
      [draftVersion({ permissions_json: { read: null } })],
      removedPreview,
    )
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').exists()).toBe(false)
    expect(selectedValue(wrapper, 'agent-permission-read')).toBe('__remove__')
    expect(optionValues(wrapper, 'agent-permission-read')).toContain('__remove__')
    expect(optionLabels(wrapper, 'agent-permission-read').join(' ')).toContain('Remove inherited allow')
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    expect((patch?.[1].body as Record<string, unknown>).permissions_json).toEqual({ read: null })
    wrapper.unmount()
  })

  it('validates capability tokens before saving or publishing', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'])
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-editor-capabilities"]').setValue('bad@cap')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').text()).toContain('bad@cap')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(apiPATCH).not.toHaveBeenCalled()
    expect(wrapper.find('#agent-editor-capabilities-error').text()).toContain('bad@cap')
    wrapper.unmount()
  })

  it('normalises an empty base preview and handles a preview response with no body', async () => {
    const current = draftVersion({
      id: 'draft-1',
      version_no: 1,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
    })
    seedDraftEdit(
      ['agent.update'],
      [current],
      { resolved_digest: 'empty-digest', resolved_json: {}, provenance: {} },
      'draft-1',
    )
    const empty = await mountEdit()
    expect(empty.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('empty-digest')
    empty.unmount()

    seedDraftEdit(['agent.update'])
    const base = apiGET.getMockImplementation() as (url: string, init?: unknown) => Promise<unknown>
    apiGET.mockImplementation((url: string, init?: unknown) => {
      if (url === PREVIEW_URL) return Promise.resolve({ data: undefined, error: undefined })
      return base(url, init)
    })
    const missing = await mountEdit()
    expect(missing.find('[data-testid="agent-resolved-preview-error"]').exists()).toBe(false)
    missing.unmount()
  })

  it('handles refreshing a preview when the agent has no versions', async () => {
    seedDraftEdit(['agent.update'], [])
    const base = apiGET.getMockImplementation() as (url: string, init?: unknown) => Promise<unknown>
    apiGET.mockImplementation((url: string, init?: unknown) => {
      if (url === '/api/v1/agents/{agent_id}') {
        return Promise.resolve({
          data: {
            id: 'agent-1',
            name: 'Child Agent',
            description: 'D',
            kind: 'harness',
            slug: 'child',
            prompt_template: 'Legacy',
            model_backend_id: 'mb-1',
            input_schema_id: 'schema-1',
            output_schema_id: 'schema-1',
            current_version_id: null,
            template_id: null,
            required_environment_capabilities: [],
            agent_commands: null,
            is_executable: true,
          },
        })
      }
      return base(url, init)
    })
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-resolved-preview-refresh"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-resolved-preview-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('surfaces rebase rejection errors and handles non-inherited null permissions', async () => {
    const versions = [
      draftVersion({ parent_version_id: 'ver-1', parent_version_no: 1, version_no: 3 }),
      draftVersion({ id: 'ver-2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null }),
      draftVersion({ id: 'ver-1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null }),
    ]
    seedDraftEdit(['agent.update', 'agent.publish', 'secret.use'], versions)
    apiPATCH.mockImplementation((url: string) => {
      if (url === VERSION_PATCH_URL) return Promise.reject(new Error('rebase threw'))
      return Promise.resolve({ data: {}, error: undefined })
    })
    const rejected = await mountEdit()
    await rejected.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    await flushPromises()
    expect(rejected.find('[data-testid="agent-editor-submit-error"]').text()).toContain('rebase threw')
    rejected.unmount()
    apiPATCH.mockClear()

    seedDraftEdit(['agent.update'], [
      draftVersion({ permissions_json: { read: 'bogus', shell: null } }),
    ])
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').exists()).toBe(false)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => call[0] === VERSION_PATCH_URL)).toBe(true))
    const patch = apiPATCH.mock.calls.find((call) => call[0] === VERSION_PATCH_URL)
    expect((patch?.[1].body as Record<string, unknown>).permissions_json).toEqual({ shell: null })
    wrapper.unmount()
  })

  it('reports malformed file snippet secret and permission rows', async () => {
    const scenarios: {
      overrides: Record<string, unknown>
      permissions?: string[]
      preview?: Record<string, unknown>
      expected: string
    }[] = [
      { overrides: { files: [{ path: '../bad', mode: 'include', content: 'x' }] }, expected: 'relative normalised path' },
      {
        overrides: {
          files: [
            { path: 'skill/a/SKILL.md', mode: 'include', content: 'x' },
            { path: 'skill/a/SKILL.md', mode: 'include', content: 'y' },
          ],
        },
        expected: 'already declared in this version',
      },
      { overrides: { files: [{ path: 'skill/a/SKILL.md', mode: 'include', content: ' ' }] }, expected: 'Enter the file content' },
      { overrides: { files: [{ path: 'skill/c/SKILL.md', mode: 'include' }] }, expected: 'Enter the file content' },
      {
        overrides: { snippets: [{ mode: 'include', target_key: '', snippet_version_id: 'sv-1' }] },
        expected: 'Select a snippet and an exact version',
      },
      {
        overrides: { snippets: [{ mode: 'include', target_key: 'no-version' }] },
        expected: 'Select a snippet and an exact version',
      },
      {
        overrides: { secret_refs: [{ env_var: 'bad-name', mode: 'include', secret_key: 'secretref://K' }] },
        permissions: ['agent.update', 'secret.use'],
        expected: 'Use an environment variable name',
      },
      {
        overrides: {
          secret_refs: [
            { env_var: 'KEY', mode: 'include', secret_key: 'secretref://A' },
            { env_var: 'KEY', mode: 'include', secret_key: 'secretref://B' },
          ],
        },
        permissions: ['agent.update', 'secret.use'],
        expected: 'already declared',
      },
      {
        overrides: {
          secret_refs: [
            { env_var: 'KEY', mode: 'include', secret_key: 'secretref://A' },
            { env_var: 'OTHER', mode: 'include', secret_key: null },
          ],
        },
        permissions: ['agent.update', 'secret.use'],
        expected: 'Enter a reference',
      },
    ]
    for (const scenario of scenarios) {
      seedDraftEdit(
        scenario.permissions ?? ['agent.update'],
        [draftVersion(scenario.overrides)],
        scenario.preview ?? previewPayload,
      )
      const wrapper = await mountEdit()
      expect(wrapper.find('[data-testid="agent-editor-resource-error"]').text(), scenario.expected).toContain(scenario.expected)
      wrapper.unmount()
    }
  })

  it('reports permission removal errors for ask and deny inherited values', async () => {
    const askPreview = {
      ...previewPayload,
      resolved_json: { ...previewPayload.resolved_json, permissions: { shell: 'ask' } },
      provenance: { ...previewPayload.provenance, permission: [{ targetKey: 'shell', value: 'ask', origin: 'parent' }] },
    }
    seedDraftEdit(['agent.update'], [draftVersion({ permissions_json: { shell: null } })], askPreview)
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-editor-resource-error"]').text()).toContain('cannot be widened')
    wrapper.unmount()
  })

  it('checks a direct parent with no match and retries with a newer parent', async () => {
    const draft = draftVersion({
      parent_version_id: 'source-v1',
      parent_version_no: 1,
      parent_agent_id: 'source-agent',
    })
    seedDraftEdit(['agent.update'], [draft])
    const base = apiGET.getMockImplementation() as (url: string, init?: { params?: { path?: { agent_id?: string } } }) => Promise<unknown>
    let failing = true
    let items: Record<string, unknown>[] = []
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        if (failing) return Promise.resolve({ data: undefined, error: { detail: 'auto lookup failed' } })
        return Promise.resolve({ data: { items, has_more: false } })
      }
      return base(url, init)
    })
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('auto lookup failed')
    failing = false
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('could not be located')

    items = [
      draftVersion({ id: 'source-v1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null }),
      draftVersion({ id: 'source-v2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null }),
    ]
    const button = wrapper.find('[data-testid="agent-inheritance-check-parent"]')
    await Promise.all([button.trigger('click'), button.trigger('click')])
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('v2')
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toBe('')
    wrapper.unmount()
  })

  it('scans paginated agents and reports fallback lookup failures', async () => {
    const draft = draftVersion({ parent_version_id: 'source-v1', parent_version_no: 1 })
    seedDraftEdit(['agent.update'], [draft])
    const base = apiGET.getMockImplementation() as (
      url: string,
      init?: { params?: { path?: { agent_id?: string }; query?: { page?: number } } },
    ) => Promise<unknown>
    let agentsMode = 'pages'
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string }; query?: { page?: number } } }) => {
      if (url === '/api/v1/agents') {
        if (agentsMode === 'error') return Promise.resolve({ data: undefined, error: { detail: 'agents down' } })
        if (agentsMode === 'empty') return Promise.resolve({ data: undefined })
        const page = init?.params?.query?.page ?? 1
        if (page === 1) {
          return Promise.resolve({
            data: {
              items: [
                { id: 'agent-1', name: 'Child' },
                { id: 'other', name: 'Other' },
              ],
              total: 101,
            },
          })
        }
        return Promise.resolve({ data: { items: [{ id: 'source-agent', name: 'Base' }], total: 101 } })
      }
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'other') {
        return Promise.resolve({
          data: { items: [draftVersion({ id: 'not-parent' })], has_more: false },
        })
      }
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        return Promise.resolve({
          data: {
            items: [draftVersion({ id: 'source-v1', status: 'published', parent_version_id: null })],
            has_more: false,
          },
        })
      }
      return base(url, init)
    })
    const wrapper = await mountEdit()
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('No newer published parent')
    await flushPromises()

    const missing = await mountEdit()
    agentsMode = 'error'
    await missing.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(missing.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('agents down')
    agentsMode = 'empty'
    await missing.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    await flushPromises()
    expect(missing.find('[data-testid="agent-inheritance-check-message"]').text()).toContain('could not be located')
    missing.unmount()
    wrapper.unmount()
  })

  it('handles parent version pages with no items or a repeated cursor', async () => {
    const draft = draftVersion({
      parent_version_id: 'source-v1',
      parent_version_no: 1,
      parent_agent_id: 'source-agent',
      parent_agent_name: 'Base Agent',
    })
    const parentVersion = draftVersion({
      id: 'source-v1',
      version_no: 1,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
    })
    seedDraftEdit(['agent.update'], [draft])
    const base = apiGET.getMockImplementation() as (url: string, init?: { params?: { path?: { agent_id?: string } } }) => Promise<unknown>
    let mode = 'no-data'
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        if (mode === 'no-data') return Promise.resolve({ data: undefined })
        if (mode === 'no-cursor') {
          return Promise.resolve({ data: { items: [parentVersion], has_more: true } })
        }
        return Promise.resolve({ data: { items: [parentVersion], has_more: true, next_cursor: 'same' } })
      }
      return base(url, init)
    })
    const noData = await mountEdit()
    expect(noData.find('[data-testid="agent-inheritance-parent-newer"]').exists()).toBe(false)
    noData.unmount()

    mode = 'no-cursor'
    seedDraftEdit(['agent.update'], [draft])
    const base2 = apiGET.getMockImplementation() as (url: string, init?: { params?: { path?: { agent_id?: string } } }) => Promise<unknown>
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        return Promise.resolve({ data: { items: [parentVersion], has_more: true } })
      }
      return base2(url, init)
    })
    const noCursor = await mountEdit()
    expect(noCursor.find('[data-testid="agent-inheritance-parent-newer"]').exists()).toBe(false)
    noCursor.unmount()

    seedDraftEdit(['agent.update'], [draft])
    const base3 = apiGET.getMockImplementation() as (url: string, init?: { params?: { path?: { agent_id?: string } } }) => Promise<unknown>
    let sourceCalls = 0
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === VERSION_URL && init?.params?.path?.agent_id === 'source-agent') {
        sourceCalls += 1
        return Promise.resolve({ data: { items: [parentVersion], has_more: true, next_cursor: 'same' } })
      }
      return base3(url, init)
    })
    const repeated = await mountEdit()
    expect(sourceCalls).toBe(2)
    expect(repeated.find('[data-testid="agent-inheritance-parent-newer"]').exists()).toBe(false)
    repeated.unmount()
  })

  it('skips preview loading for an inline source version', async () => {
    route.name = 'agent-create'
    route.params = {}
    route.query = { start_from: 'existing' }
    const inline = draftVersion({ id: 'inline-v1', version_no: 1, status: 'published', kind: 'inline_llm', parent_version_id: null, parent_version_no: null })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] } })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] } })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents') {
        return Promise.resolve({ data: { items: [{ id: 'source-agent', name: 'Base', description: 'D', kind: 'inline_llm', prompt_template: 'Base prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] } })
      }
      if (url === VERSION_URL) return Promise.resolve({ data: { items: [inline], has_more: false } })
      if (url === '/api/v1/snippets' || url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    const wrapper = mount(AgentEditorView, { global: { plugins: [createPinia()] } })
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'source-agent')
    await vi.waitFor(() => expect(optionValues(wrapper, 'agent-editor-start-version')).toHaveLength(2))
    await choose(wrapper, 'agent-editor-start-version', 'inline-v1')
    await nextTick()
    expect(selectedValue(wrapper, 'agent-editor-kind')).toBe('inline_llm')
    expect(apiGET.mock.calls.filter((call) => call[0] === PREVIEW_URL)).toHaveLength(0)
    wrapper.unmount()
  })

  it('surfaces a thrown publish error', async () => {
    seedDraftEdit(['agent.update', 'agent.publish'])
    const wrapper = await mountEdit()
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/publish') {
        return Promise.reject(new Error('publish threw'))
      }
      return Promise.resolve({ data: { id: 'draft-1', version_no: 2, status: 'draft', kind: 'harness' }, error: undefined })
    })
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('publish threw')
    wrapper.unmount()
  })

  it('covers create-mode parent label fallbacks and parent guards', async () => {
    route.name = 'agent-create'
    route.params = {}
    route.query = { start_from: 'existing' }
    const sourceAgent = {
      id: 'source-agent',
      name: 'Base Agent',
      description: 'D',
      kind: 'harness',
      prompt_template: 'P',
      model_backend_id: 'mb-1',
      input_schema_id: 'schema-1',
      output_schema_id: 'schema-1',
    }
    const sourceVersion = draftVersion({
      id: 'source-v1',
      version_no: 1,
      status: 'published',
      parent_version_id: null,
      parent_version_no: null,
    })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] } })
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'fallback', display_name: '' }] } })
      }
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [sourceAgent], total: 1 } })
      if (url === VERSION_URL) return Promise.resolve({ data: { items: [sourceVersion], has_more: false } })
      if (url === '/api/v1/snippets' || url === '/api/v1/mcp-servers') return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: { items: [] } })
    })
    apiPATCH.mockResolvedValue({ data: { id: 'draft-1' } })
    const wrapper = mount(AgentEditorView, { global: { plugins: [createPinia()] } })
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await flushPromises()
    expect(optionLabels(wrapper, 'agent-editor-model-backend')).toContain('fallback')
    const vm = wrapper.vm as unknown as {
      selectedAgentId: string
      selectedAgentVersionId: string
      parentVersionId: string
      checkParentUpdates: () => Promise<void>
      recomputeParentNewer: () => void
      rebaseOntoNewerParent: () => Promise<void>
    }
    vm.selectedAgentId = 'missing-agent'
    await nextTick()
    vm.selectedAgentVersionId = 'ghost-version'
    await nextTick()
    expect(wrapper.find('[data-testid="agent-inheritance-no-parent"]').exists()).toBe(true)
    await choose(wrapper, 'agent-editor-start-agent', 'source-agent')
    await flushPromises()
    await choose(wrapper, 'agent-editor-start-version', 'source-v1')
    await flushPromises()
    vm.selectedAgentVersionId = 'ghost-version'
    await nextTick()
    expect(wrapper.find('[data-testid="agent-inheritance-no-parent"]').exists()).toBe(true)
    vm.parentVersionId = 'ghost-parent'
    vm.recomputeParentNewer()
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').exists()).toBe(false)
    await vm.checkParentUpdates()
    await vm.rebaseOntoNewerParent()
    expect(apiPATCH).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('guards rebase and parent checks without permission or in-flight state', async () => {
    const versions = [
      draftVersion({ id: 'draft-1', version_no: 3, parent_version_id: 'ver-1', parent_version_no: 1 }),
      { ...draftVersion(), id: 'ver-2', version_no: 2, status: 'published', parent_version_id: null, parent_version_no: null },
      { ...draftVersion(), id: 'ver-1', version_no: 1, status: 'published', parent_version_id: null, parent_version_no: null },
    ]
    seedDraftEdit(['agent.list'], versions)
    const wrapper = await mountEdit()
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').exists()).toBe(true)
    const vm = wrapper.vm as unknown as {
      parentVersionId: string
      rebasing: boolean
      checkParentUpdates: () => Promise<void>
      rebaseOntoNewerParent: () => Promise<void>
    }
    apiPATCH.mockClear()
    await vm.rebaseOntoNewerParent()
    expect(apiPATCH).not.toHaveBeenCalled()
    vm.rebasing = true
    await vm.rebaseOntoNewerParent()
    expect(apiPATCH).not.toHaveBeenCalled()
    vm.rebasing = false
    vm.parentVersionId = ''
    await vm.checkParentUpdates()
    expect(wrapper.find('[data-testid="agent-inheritance-check-message"]').text()).toBe('')
    wrapper.unmount()
  })
})

describe('agent editor payload builders', () => {
  function payloadContext(): AgentEditorPayloadContext {
    return {
      form: initialAgentForm(),
      originalSchemas: { input_schema_id: null, output_schema_id: null },
      preservedSettings: createPreservedSettings(),
      parentVersionId: '',
      startFromLibraryId: null,
      canEditSecrets: false,
      localPermissions: {},
      snippetOps: [],
      fileOps: [],
      mcpOps: [],
      secretOps: [],
    }
  }

  it('defaults empty schema and backend bindings on create', () => {
    const ctx = payloadContext()
    const body = agentCreateBody(ctx)
    expect(body.input_schema_id).toBe('')
    expect(body.output_schema_id).toBe('')
    expect(body.model_backend_id).toBe('')
  })

  it('sends changed schema bindings including clearing them', () => {
    const cleared = payloadContext()
    cleared.originalSchemas = { input_schema_id: 'schema-1', output_schema_id: 'schema-2' }
    const clearedBody = agentUpdateBody(cleared)
    expect(clearedBody.model_backend_id).toBeNull()
    expect(clearedBody.input_schema_id).toBeNull()
    expect(clearedBody.output_schema_id).toBeNull()
  })
})
