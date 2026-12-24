import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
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
import { api } from '../lib/api/client'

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

function seedDraftEdit(permissions: string[], versions: Record<string, unknown>[] = [draftVersion()]) {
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
          current_version_id: 'draft-1',
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    }
    if (url === VERSION_URL) return Promise.resolve({ data: { items: versions }, error: undefined })
    if (url === PREVIEW_URL) return Promise.resolve({ data: previewPayload, error: undefined })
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

    await wrapper.find('[data-testid="agent-snippet-editor-picker"]').setValue('s1')
    await flushPromises()
    await wrapper.find('[data-testid="agent-snippet-editor-version"]').setValue('sv-2')
    await nextTick()
    await wrapper.find('[data-testid="agent-snippet-editor-add"]').trigger('click')

    await wrapper.find('[data-testid="agent-file-editor-path"]').setValue('command/check.md')
    await wrapper.find('[data-testid="agent-file-editor-content"]').setValue('Check this')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')

    await wrapper.find('[data-testid="agent-mcp-editor-server"]').setValue('mcp-2')
    await nextTick()
    await wrapper.find('[data-testid="agent-mcp-editor-add"]').trigger('click')

    await wrapper.find('[data-testid="agent-secret-editor-env-var"]').setValue('NEW_KEY')
    await wrapper.find('[data-testid="agent-secret-editor-reference"]').setValue('secretref://NEW_KEY')
    await wrapper.find('[data-testid="agent-secret-editor-purpose"]').setValue('review model')
    await wrapper.find('[data-testid="agent-secret-editor-add"]').trigger('click')

    await wrapper.find('[data-testid="agent-permission-write"]').setValue('deny')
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
        return Promise.resolve({ data: { items: [{ id: 'source-agent', name: 'Base Agent' }], total: 1 } })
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
})
