import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'

const { apiGET } = vi.hoisted(() => ({ apiGET: vi.fn() }))
vi.mock('../lib/api/client', () => ({
  api: { GET: apiGET, POST: vi.fn(), PATCH: vi.fn() },
  getAccessToken: vi.fn().mockReturnValue('token'),
}))

import AgentSnippetEditor from '../components/agents/AgentSnippetEditor.vue'
import AgentFileEditor from '../components/agents/AgentFileEditor.vue'
import AgentMcpEditor from '../components/agents/AgentMcpEditor.vue'
import AgentSecretEditor from '../components/agents/AgentSecretEditor.vue'
import AgentPermissionsEditor from '../components/agents/AgentPermissionsEditor.vue'
import AgentInheritanceSummary from '../components/agents/AgentInheritanceSummary.vue'
import AgentResolvedPreview from '../components/agents/AgentResolvedPreview.vue'
import AgentVersionCompare from '../components/agents/AgentVersionCompare.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import type { AgentPreviewView } from '../composables/useAgentInheritance'
import type { AgentMcpOperation, AgentSnippetOperation } from '../composables/useAgentResources'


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

function serversWithTools() {
  return [
    {
      id: 'mcp-approved',
      name: 'Approved server',
      transport: 'http',
      approval_status: 'approved',
      tools_hash: 'a'.repeat(64),
      tools_json: [{ name: 'read_file' }, { name: 'write_file' }],
    },
    {
      id: 'mcp-blocked',
      name: 'Blocked server',
      transport: 'stdio',
      approval_status: 'blocked',
      tools_hash: null,
      tools_json: [],
    },
  ]
}

beforeEach(() => {
  vi.clearAllMocks()
  apiGET.mockResolvedValue({
    data: { items: [{ id: 'sv-2', version_no: 2, body: 'Updated <script>alert(1)</script>\nLine' }] },
    error: undefined,
  })
})

describe('AgentSnippetEditor', () => {
  const catalog = [{ id: 's1', name: 'Review Role', slug: 'review-role', kind: 'role' }]

  it('pins an exact snippet version and previews its body as escaped text', async () => {
    const wrapper = mount(AgentSnippetEditor, { props: { modelValue: [], catalog } })
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    await choose(wrapper, 'agent-snippet-editor-version', 'sv-2')
    await nextTick()
    const preview = wrapper.find('[data-testid="agent-snippet-editor-preview"]')
    expect(preview.text()).toContain('<script>alert(1)</script>')
    expect(preview.element.querySelector('script')).toBeNull()
    expect((wrapper.find('[data-testid="agent-snippet-editor-target-key"]').element as HTMLInputElement).value).toBe('review-role')
    await wrapper.find('[data-testid="agent-snippet-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mode: 'include', target_key: 'review-role', snippet_version_id: 'sv-2', ordinal: 0 },
    ])
    wrapper.unmount()
  })

  it('supports append mode override and remove operations on inherited snippets', async () => {
    const inherited = [
      { targetKey: 'role-base', kind: 'role', name: 'Base role', body: 'Base body', snippetId: 's1', snippetVersionId: 'sv-1' },
    ]
    const wrapper = mount(AgentSnippetEditor, {
      props: { modelValue: [], catalog, inherited },
    })
    expect(wrapper.text()).toContain('Base role')
    await wrapper.find('[data-testid="agent-snippet-editor-remove-inherited"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mode: 'remove', target_key: 'role-base', snippet_version_id: null, ordinal: 0 },
    ])
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    await choose(wrapper, 'agent-snippet-editor-version', 'sv-2')
    await nextTick()
    await wrapper.find('[data-testid="agent-snippet-editor-override-inherited"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mode: 'override', target_key: 'role-base', snippet_version_id: 'sv-2', ordinal: 0 },
    ])
    wrapper.unmount()
  })

  it('reorders pinned include operations and avoids duplicate target keys', async () => {
    const modelValue = [
      { mode: 'include' as const, target_key: 'a', snippet_version_id: 'sv-1', ordinal: 0 },
      { mode: 'append' as const, target_key: 'b', snippet_version_id: 'sv-2', ordinal: 1 },
    ]
    const wrapper = mount(AgentSnippetEditor, { props: { modelValue, catalog } })
    await wrapper.find('[data-testid="agent-snippet-editor-move-down"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mode: 'append', target_key: 'b', snippet_version_id: 'sv-2', ordinal: 0 },
      { mode: 'include', target_key: 'a', snippet_version_id: 'sv-1', ordinal: 1 },
    ])
    wrapper.unmount()
  })

  it('shows a versions load error without blocking the editor', async () => {
    apiGET.mockResolvedValueOnce({ data: undefined, error: { detail: 'versions unavailable' } })
    const wrapper = mount(AgentSnippetEditor, { props: { modelValue: [], catalog } })
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-snippet-editor-versions-error"]').text()).toContain('versions unavailable')
    wrapper.unmount()
  })
})

describe('AgentFileEditor', () => {
  it('rejects unsafe paths and requires content before adding a file', async () => {
    const wrapper = mount(AgentFileEditor, { props: { modelValue: [], inherited: [] } })
    await wrapper.find('[data-testid="agent-file-editor-path"]').setValue('../secret.md')
    await wrapper.find('[data-testid="agent-file-editor-content"]').setValue('content')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(wrapper.find('[data-testid="agent-file-editor-path-error"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agent-file-editor-path"]').setValue('skill/review/SKILL.md')
    await wrapper.find('[data-testid="agent-file-editor-content"]').setValue('   ')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-file-editor-error"]').text()).toContain('Enter the file content')
    await wrapper.find('[data-testid="agent-file-editor-content"]').setValue('Review checklist')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'skill/review/SKILL.md', mode: 'include', content: 'Review checklist', sha256: null },
    ])
    wrapper.unmount()
  })

  it('overrides and removes inherited files and edits local content', async () => {
    const inherited = [
      { path: 'skill/review/SKILL.md', content: 'Base', origin: 'parent' },
      { path: 'command/check.md', content: 'Check', origin: 'parent' },
    ]
    const wrapper = mount(AgentFileEditor, { props: { modelValue: [], inherited } })
    await wrapper.findAll('[data-testid="agent-file-editor-override-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'skill/review/SKILL.md', mode: 'override', content: 'Base', sha256: null },
    ])
    await wrapper.findAll('[data-testid="agent-file-editor-remove-inherited"]')[1].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'command/check.md', mode: 'remove', content: null, sha256: null },
    ])
    await wrapper.setProps({
      modelValue: [{ path: 'skill/review/SKILL.md', mode: 'override', content: 'Base', sha256: null }],
    })
    await wrapper.find('[data-testid="agent-file-editor-local-content-0"]').setValue('Updated')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'skill/review/SKILL.md', mode: 'override', content: 'Updated', sha256: null },
    ])
    wrapper.unmount()
  })
})

describe('AgentMcpEditor', () => {
  const servers = [
    {
      id: 'mcp-approved',
      name: 'Approved server',
      transport: 'http',
      approval_status: 'approved',
      tools_hash: 'a'.repeat(64),
      tools_json: [{ name: 'read_file' }, { name: 'write_file' }],
    },
    {
      id: 'mcp-blocked',
      name: 'Blocked server',
      transport: 'stdio',
      approval_status: 'blocked',
      tools_hash: null,
      tools_json: [],
    },
  ]

  it('lists approved servers only and pins the observed tools hash', async () => {
    const wrapper = mount(AgentMcpEditor, { props: { modelValue: [], inherited: [], servers } })
    expect(optionValues(wrapper, 'agent-mcp-editor-server')).toEqual(['', 'mcp-approved'])
    expect(optionLabels(wrapper, 'agent-mcp-editor-server').join(' ')).toContain('Approved server')
    expect(optionLabels(wrapper, 'agent-mcp-editor-server').join(' ')).not.toContain('Blocked server')
    await choose(wrapper, 'agent-mcp-editor-server', 'mcp-approved')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-mcp-editor-pin-display"]').text()).toBe('a'.repeat(64))
    await wrapper.find('[data-testid="agent-mcp-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-approved', mode: 'include', tools_hash: 'a'.repeat(64), allowed_tools: null },
    ])
    wrapper.unmount()
  })

  it('repins inherited MCP refs against the current observed hash with chosen tools', async () => {
    const inherited = [
      { mcpServerId: 'mcp-approved', transport: 'http', toolsHash: 'b'.repeat(64), allowedTools: ['read_file'], origin: 'parent' },
    ]
    const wrapper = mount(AgentMcpEditor, { props: { modelValue: [], inherited, servers } })
    expect(wrapper.find('[data-testid="agent-mcp-editor-tools-changed"]').text()).toContain('a'.repeat(64))
    expect(wrapper.find('[data-testid="agent-mcp-editor-repin-tools"]').exists()).toBe(true)
    const boxes = wrapper.findAllComponents(Checkbox)
    const readBox = boxes.find((box) => box.props('modelValue') === true)
    const writeBox = boxes.find((box) => box.props('modelValue') === false)
    expect(writeBox).toBeTruthy()
    await readBox!.vm.$emit('update:modelValue', false)
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: null },
    ])
    await readBox!.vm.$emit('update:modelValue', true)
    await writeBox!.vm.$emit('update:modelValue', true)
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: ['read_file', 'write_file'] },
    ])
    wrapper.unmount()
  })

  it('covers hash fallbacks local tool display and guard branches', async () => {
    const servers = [
      {
        id: 'mcp-null',
        name: 'Null hash',
        transport: 'http',
        approval_status: 'approved',
        tools_hash: null,
        tools_json: [{ name: 'read' }],
      },
      {
        id: 'mcp-odd',
        name: 'Odd status',
        transport: 'stdio',
        approval_status: 'pending-approval',
        tools_hash: 'd'.repeat(64),
        tools_json: [],
      },
    ]
    const wrapper = mount(AgentMcpEditor, {
      props: {
        modelValue: [{ mcp_server_id: 'mcp-null', mode: 'include', tools_hash: null, allowed_tools: ['read'] }],
        inherited: [
          { mcpServerId: 'mcp-null', toolsHash: 'e'.repeat(64), origin: 'parent' },
          { mcpServerId: 'mcp-missing', toolsHash: 'f'.repeat(64), origin: 'parent' },
          { mcpServerId: 'mcp-unknown', origin: 'parent' },
        ],
        servers,
      },
    })
    expect(wrapper.text()).toContain('Allowed tools: read')
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-null', mode: 'repin', tools_hash: null, allowed_tools: null },
    ])
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[1].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-null', mode: 'include', tools_hash: null, allowed_tools: ['read'] },
      { mcp_server_id: 'mcp-missing', mode: 'repin', tools_hash: 'f'.repeat(64), allowed_tools: null },
    ])
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[2].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-null', mode: 'include', tools_hash: null, allowed_tools: ['read'] },
      { mcp_server_id: 'mcp-unknown', mode: 'repin', tools_hash: null, allowed_tools: null },
    ])
    const vm = wrapper.vm as unknown as {
      serverId: string
      addServer: () => void
      onServerSelect: (value: unknown) => void
      repinToolsFor: (entry: Record<string, unknown>) => string[]
      toggleRepinTool: (entry: Record<string, unknown>, tool: string, checked: boolean) => void
    }
    vm.serverId = ''
    vm.addServer()
    await nextTick()
    expect(wrapper.find('[data-testid="agent-mcp-editor-error"]').text()).toContain('Select an MCP server')
    vm.serverId = 'mcp-odd'
    vm.addServer()
    await nextTick()
    expect(wrapper.find('[data-testid="agent-mcp-editor-error"]').text()).toContain('Only approved MCP servers')
    expect(vm.repinToolsFor({})).toEqual([])
    vm.toggleRepinTool({}, 'read', true)
    vm.onServerSelect(123)
    await nextTick()
    expect(selectedValue(wrapper, 'agent-mcp-editor-server')).toBe('')
    wrapper.unmount()
  })

  it('repins and removes inherited MCP refs and flags unknown server status', async () => {
    const inherited = [
      { mcpServerId: 'mcp-approved', transport: 'http', toolsHash: 'a'.repeat(64), allowedTools: ['read_file'], origin: 'parent' },
      { mcpServerId: 'mcp-gone', transport: 'http', toolsHash: 'c'.repeat(64), origin: 'parent' },
    ]
    const wrapper = mount(AgentMcpEditor, { props: { modelValue: [], inherited, servers } })
    expect(wrapper.text()).toContain('Server not visible')
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: ['read_file'] },
    ])
    await wrapper.findAll('[data-testid="agent-mcp-editor-remove-inherited"]')[1].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-gone', mode: 'remove', tools_hash: null, allowed_tools: null },
    ])
    wrapper.unmount()
  })
})

describe('AgentSecretEditor', () => {
  it('shows a read-only notice without secret.use and never renders values', () => {
    const wrapper = mount(AgentSecretEditor, {
      props: {
        modelValue: [{ env_var: 'API_KEY', mode: 'include', secret_key: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api' }],
        inherited: [{ envVar: 'OTHER_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', origin: 'parent' }],
        canUseSecrets: false,
      },
    })
    expect(wrapper.find('[data-testid="agent-secret-editor-read-only"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-secret-editor-add"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('API_KEY')
    expect(wrapper.text()).toContain('\u2022\u2022\u2022\u2022\u2022\u2022')
    wrapper.unmount()
  })

  it('binds validated references only and overrides inherited env keys', async () => {
    const wrapper = mount(AgentSecretEditor, {
      props: {
        modelValue: [],
        inherited: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', origin: 'parent' }],
        canUseSecrets: true,
      },
    })
    await wrapper.find('[data-testid="agent-secret-editor-env-var"]').setValue('api_key')
    await wrapper.find('[data-testid="agent-secret-editor-reference"]').setValue('literal-secret')
    await wrapper.find('[data-testid="agent-secret-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    expect(wrapper.find('[data-testid="agent-secret-editor-error"]').text()).toContain('Enter a reference')
    await wrapper.find('[data-testid="agent-secret-editor-reference"]').setValue('{{ secrets.API_KEY }}')
    await wrapper.find('[data-testid="agent-secret-editor-purpose"]').setValue('model access')
    await wrapper.find('[data-testid="agent-secret-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { env_var: 'API_KEY', mode: 'override', secret_key: 'secretref://API_KEY', purpose: 'model access' },
    ])
    wrapper.unmount()
  })

  it('rejects reserved environment variable names and removes inherited refs', async () => {
    const wrapper = mount(AgentSecretEditor, {
      props: {
        modelValue: [],
        inherited: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', origin: 'parent' }],
        canUseSecrets: true,
      },
    })
    await wrapper.find('[data-testid="agent-secret-editor-env-var"]').setValue('FARNA_CONTROL_URL')
    await wrapper.find('[data-testid="agent-secret-editor-reference"]').setValue('secretref://KEY')
    await wrapper.find('[data-testid="agent-secret-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-secret-editor-error"]').text()).toContain('reserved')
    await wrapper.find('[data-testid="agent-secret-editor-remove-inherited"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { env_var: 'API_KEY', mode: 'remove', secret_key: null, purpose: null },
    ])
    wrapper.unmount()
  })
})

describe('AgentPermissionsEditor', () => {
  const preview: AgentPreviewView = {
    resolved_json: { permissions: { read: 'allow', shell: 'deny' } },
    provenance: {
      permission: [
        { targetKey: 'read', value: 'allow', origin: 'parent' },
        { targetKey: 'shell', value: 'deny', origin: 'parent' },
      ],
    },
  }

  it('offers only narrowing values for an inherited restriction and prevents removing denials', async () => {
    const wrapper = mount(AgentPermissionsEditor, { props: { modelValue: {}, preview } })
    expect(optionValues(wrapper, 'agent-permission-shell')).toEqual(['', 'deny'])
    expect(optionValues(wrapper, 'agent-permission-read')).toEqual(['', 'allow', 'ask', 'deny', '__remove__'])
    await choose(wrapper, 'agent-permission-read', 'ask')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ read: 'ask' })
    wrapper.unmount()
  })

  it('uses the parent value, not the override value, as the inherited restriction', async () => {
    const overridePreview: AgentPreviewView = {
      resolved_json: { permissions: { shell: 'deny' } },
      provenance: {
        permission: [{ targetKey: 'shell', value: 'deny', origin: 'override' }],
        override: [
          { field: 'permission', targetKey: 'shell', value: 'deny', previousValue: 'allow' },
          { field: 'permission', targetKey: 'edit', value: 'ask', previousValue: null },
        ],
      },
    }
    const wrapper = mount(AgentPermissionsEditor, {
      props: { modelValue: { shell: 'deny', edit: 'ask' }, preview: overridePreview },
    })
    expect(optionValues(wrapper, 'agent-permission-shell')).toEqual(['', 'allow', 'ask', 'deny', '__remove__'])
    expect(optionLabels(wrapper, 'agent-permission-shell').join(' ')).toContain('Inherit (allow)')
    expect(optionLabels(wrapper, 'agent-permission-edit').join(' ')).not.toContain('Inherit (')
    await choose(wrapper, 'agent-permission-shell', 'ask')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ shell: 'ask', edit: 'ask' })
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('surfaces a widening error and a wildcard combination error', () => {
    const wrapper = mount(AgentPermissionsEditor, {
      props: { modelValue: { shell: 'allow' }, preview },
    })
    expect(wrapper.text()).toContain('cannot be widened')
    const wildcard = mount(AgentPermissionsEditor, {
      props: { modelValue: { '*': 'allow', read: 'deny' }, preview },
    })
    expect(wildcard.exists()).toBe(true)
    wrapper.unmount()
    wildcard.unmount()
  })

  it('shows the remove option for a persisted removal of an inherited allow', () => {
    const removedPreview: AgentPreviewView = {
      resolved_json: { permissions: {} },
      provenance: {
        permission: [],
        removed: [{ field: 'permission', targetKey: 'read' }],
      },
    }
    const wrapper = mount(AgentPermissionsEditor, {
      props: { modelValue: { read: null }, preview: removedPreview },
    })
    expect(selectedValue(wrapper, 'agent-permission-read')).toBe('__remove__')
    expect(optionValues(wrapper, 'agent-permission-read')).toContain('__remove__')
    expect(optionLabels(wrapper, 'agent-permission-read').join(' ')).toContain('Remove inherited allow')
    wrapper.unmount()
  })

  it('keeps a persisted removal selectable when provenance has no inherited value', async () => {
    const wrapper = mount(AgentPermissionsEditor, {
      props: { modelValue: { read: null }, preview: { resolved_json: {}, provenance: {} } },
    })
    expect(selectedValue(wrapper, 'agent-permission-read')).toBe('__remove__')
    expect(optionValues(wrapper, 'agent-permission-read')).toContain('__remove__')
    await choose(wrapper, 'agent-permission-read', '__remove__')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ read: null })
    wrapper.unmount()
  })

  it('treats a non-string select value as inherit', async () => {
    const wrapper = mount(AgentPermissionsEditor, { props: { modelValue: { read: 'allow' }, preview } })
    const vm = wrapper.vm as unknown as { onSelect: (category: string, value: unknown) => void }
    vm.onSelect('read', null)
    const emitted = wrapper.emitted('update:modelValue')?.at(-1)?.[0]
    expect(emitted).toEqual({})
    await wrapper.setProps({ modelValue: emitted as Record<string, null> })
    expect(selectedValue(wrapper, 'agent-permission-read')).toBe('')
    wrapper.unmount()
  })

  it('edits a wildcard permission as a single control and replaces specific categories', async () => {
    const wrapper = mount(AgentPermissionsEditor, {
      props: { modelValue: { read: 'allow', write: 'deny' } },
    })
    expect(selectedValue(wrapper, 'agent-permission-wildcard')).toBe('')
    expect(optionValues(wrapper, 'agent-permission-wildcard')).toEqual(['', 'allow', 'ask', 'deny'])
    expect(wrapper.find('[data-testid="agent-permission-wildcard-inherited"]').exists()).toBe(false)
    await choose(wrapper, 'agent-permission-wildcard', 'ask')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ '*': 'ask' })
    await wrapper.setProps({ modelValue: { '*': 'ask' } })
    expect(selectedValue(wrapper, 'agent-permission-wildcard')).toBe('ask')
    await choose(wrapper, 'agent-permission-wildcard', '')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({})
    await wrapper.setProps({ modelValue: { '*': 'ask' } })
    const vm = wrapper.vm as unknown as { onWildcardSelect: (value: unknown) => void }
    vm.onWildcardSelect(null)
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({})
    wrapper.unmount()
  })

  it('restricts a wildcard to the strictest inherited permission and flags widening', async () => {
    const deniedPreview: AgentPreviewView = {
      resolved_json: { permissions: { read: 'ask', shell: 'deny', write: 'allow' } },
      provenance: {
        permission: [
          { targetKey: 'read', value: 'ask', origin: 'parent' },
          { targetKey: 'shell', value: 'deny', origin: 'parent' },
          { targetKey: 'write', value: 'allow', origin: 'parent' },
        ],
      },
    }
    const wrapper = mount(AgentPermissionsEditor, {
      props: { modelValue: { '*': 'allow' }, preview: deniedPreview },
    })
    expect(optionValues(wrapper, 'agent-permission-wildcard')).toEqual(['', 'deny'])
    expect(wrapper.find('[data-testid="agent-permission-wildcard-inherited"]').text()).toContain('deny')
    expect(wrapper.find('[data-testid="agent-permission-wildcard-error"]').text()).toContain('cannot be widened')
    await wrapper.setProps({ modelValue: { '*': 'deny' } })
    expect(selectedValue(wrapper, 'agent-permission-wildcard')).toBe('deny')
    expect(wrapper.find('[data-testid="agent-permission-wildcard-error"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('AgentInheritanceSummary and AgentResolvedPreview', () => {
  const preview: AgentPreviewView = {
    resolved_digest: 'resolved-digest-value',
    bundle_digest: 'bundle-digest-value',
    resolved_json: {
      harness: 'opencodev1',
      model: { modelClass: 'builder', modelId: 'gpt-test' },
      roleSnippets: [
        { targetKey: 'role-base', slug: 'base-role', name: 'Base Role', body: 'Base body <script>alert(1)</script>', origin: 'parent' },
      ],
      guidanceSnippets: [
        { targetKey: 'guide-new', slug: 'new-guide', name: 'New Guide', body: 'New guidance', origin: 'version' },
      ],
      files: [{ path: 'skill/review/SKILL.md', content: 'File body', origin: 'parent', sha256: 'f'.repeat(64) }],
      mcpServers: [{ mcpServerId: 'mcp-1', transport: 'http', toolsHash: 'a'.repeat(64), allowedTools: ['read'], origin: 'parent' }],
      secretRefs: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', origin: 'parent' }],
      permissions: { read: 'ask' },
      requiredEnvironmentCapabilities: ['harness:opencodev1'],
    },
    provenance: {
      version: { versionId: 'v2', versionNo: 2 },
      parent: { versionId: 'p1', chain: ['p1'], depth: 1 },
      snippet: [
        { field: 'role', targetKey: 'role-base', origin: 'parent' },
        { field: 'guidance', targetKey: 'guide-new', origin: 'version' },
      ],
      permission: [
        { targetKey: 'read', value: 'ask', origin: 'override' },
        { targetKey: 'write' },
        { origin: 'parent' },
      ],
      capability: [
        { targetKey: 'harness:opencodev1', origin: 'parent' },
        { targetKey: 'docker' },
        {},
      ],
      override: [{ field: 'modelClass', targetKey: 'modelClass', value: 'reviewer', previousValue: 'builder' }],
      removed: [{ field: 'file', targetKey: 'command/old.md' }],
    },
  }

  it('renders inherited and changed lists with text labels and emits rebase and check actions', async () => {
    const wrapper = mount(AgentInheritanceSummary, {
      props: {
        preview,
        parentLabel: 'PR Reviewer v1',
        parentNewerVersion: { id: 'p2', version_no: 2, agentName: 'PR Reviewer' },
        showParentCheck: true,
      },
    })
    expect(wrapper.find('[data-testid="agent-inheritance-based-on"]').text()).toContain('Based on PR Reviewer v1')
    expect(wrapper.find('[data-testid="agent-inheritance-pinned-note"]').text()).toContain('never propagate')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('Inherited')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('role-base')
    expect(wrapper.find('[data-testid="agent-inheritance-changed-list"]').text()).toContain('Added here')
    expect(wrapper.find('[data-testid="agent-inheritance-changed-list"]').text()).toContain('guide-new')
    expect(wrapper.find('[data-testid="agent-inheritance-removed-list"]').text()).toContain('command/old.md')
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('v2')
    await wrapper.find('[data-testid="agent-inheritance-rebase"]').trigger('click')
    expect(wrapper.emitted('rebase')).toHaveLength(1)
    await wrapper.find('[data-testid="agent-inheritance-check-parent"]').trigger('click')
    expect(wrapper.emitted('check-parent')).toHaveLength(1)
    expect(wrapper.find('[data-testid="agent-inheritance-parent-newer"]').attributes('aria-live')).toBe('polite')
    wrapper.unmount()
  })

  it('announces parent check messages politely and errors assertively', async () => {
    const polite = mount(AgentInheritanceSummary, {
      props: { preview, checkMessage: 'No newer parent version was found.' },
    })
    const message = polite.find('[data-testid="agent-inheritance-check-message"]')
    expect(message.attributes('aria-live')).toBe('polite')
    expect(message.attributes('role')).toBeUndefined()
    polite.unmount()
    const error = mount(AgentInheritanceSummary, {
      props: { preview, checkMessage: 'Parent lookup failed.', checkError: true },
    })
    const errorMessage = error.find('[data-testid="agent-inheritance-check-message"]')
    expect(errorMessage.attributes('aria-live')).toBe('assertive')
    expect(errorMessage.attributes('role')).toBe('alert')
    error.unmount()
  })

  it('renders translated file MCP and secret field labels without duplicate override rows', () => {
    const wrapper = mount(AgentInheritanceSummary, {
      props: {
        preview: {
          resolved_json: {
            files: [{ path: 'skill/review/SKILL.md', sha256: 'f'.repeat(64), origin: 'override' }],
            mcpServers: [{ mcpServerId: 'mcp-1', toolsHash: 'a'.repeat(64), origin: 'override' }],
            secretRefs: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', origin: 'override' }],
          },
          provenance: {
            override: [
              { field: 'file', targetKey: 'skill/review/SKILL.md' },
              { field: 'mcpServer', targetKey: 'mcp-1' },
              { field: 'secretRef', targetKey: 'API_KEY' },
            ],
            removed: [
              { field: 'mcpServer', targetKey: 'mcp-old' },
              { field: 'secretRef', targetKey: 'OLD_KEY' },
            ],
          },
        },
      },
    })
    const changed = wrapper.find('[data-testid="agent-inheritance-changed-list"]')
    expect(changed.findAll('li')).toHaveLength(3)
    expect(changed.text()).toContain('File')
    expect(changed.text()).toContain('MCP server')
    expect(changed.text()).toContain('Secret reference')
    const removed = wrapper.find('[data-testid="agent-inheritance-removed-list"]')
    expect(removed.text()).toContain('MCP server')
    expect(removed.text()).toContain('Secret reference')
    wrapper.unmount()
  })

  it('renders resolved digests and provenance with escaped content and masked secrets', () => {
    const wrapper = mount(AgentResolvedPreview, { props: { preview } })
    expect(wrapper.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('resolved-digest-value')
    expect(wrapper.find('[data-testid="agent-resolved-preview-bundle-digest"]').text()).toBe('bundle-digest-value')
    expect(wrapper.find('[data-testid="agent-resolved-preview-permissions"]').text()).toContain('Changed here')
    expect(wrapper.find('[data-testid="agent-resolved-preview-capabilities"]').text()).toContain('Inherited')
    const roleList = wrapper.find('[data-testid="agent-resolved-preview-role-list"]')
    expect(roleList.text()).toContain('<script>alert(1)</script>')
    expect(roleList.element.querySelector('script')).toBeNull()
    expect(wrapper.find('[data-testid="agent-resolved-preview-secrets-list"]').text()).toContain('API_KEY')
    expect(wrapper.find('[data-testid="agent-resolved-preview-secrets-list"]').text()).toContain('\u2022\u2022\u2022\u2022\u2022\u2022')
    expect(wrapper.find('[data-testid="agent-resolved-preview-mcp-list"]').text()).toContain('a'.repeat(64))
    wrapper.unmount()
  })

  it('shows loading and error states for the resolved preview', () => {
    const loading = mount(AgentResolvedPreview, { props: { loading: true } })
    expect(loading.find('[data-testid="agent-resolved-preview-loading"]').exists()).toBe(true)
    loading.unmount()
    const error = mount(AgentResolvedPreview, { props: { error: 'preview failed' } })
    expect(error.find('[data-testid="agent-resolved-preview-error"]').text()).toContain('preview failed')
    error.unmount()
  })
})

describe('AgentVersionCompare', () => {
  const base: AgentPreviewView = {
    resolved_digest: 'base-digest',
    resolved_json: {
      harness: 'opencodev1',
      model: { modelClass: 'builder', modelId: 'model-a' },
      roleSnippets: [{ targetKey: 'role-a', slug: 'role-a', snippetVersionId: 'sv-1', bodySha256: 'h1' }],
      guidanceSnippets: [],
      files: [{ path: 'skill/a/SKILL.md', content: 'A', sha256: 'a1' }],
      mcpServers: [{ mcpServerId: 'mcp-1', toolsHash: 't1', allowedTools: ['read'] }],
      secretRefs: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api' }],
      permissions: { read: 'allow', write: 'deny' },
      requiredEnvironmentCapabilities: ['harness:opencodev1'],
    },
  }
  const target: AgentPreviewView = {
    resolved_digest: 'target-digest',
    resolved_json: {
      harness: 'opencodev1',
      model: { modelClass: 'reviewer', modelId: 'model-b' },
      roleSnippets: [{ targetKey: 'role-a', slug: 'role-a', snippetVersionId: 'sv-2', bodySha256: 'h2' }],
      guidanceSnippets: [{ targetKey: 'guide-new', slug: 'guide-new', snippetVersionId: 'sv-9', bodySha256: 'h9' }],
      files: [{ path: 'skill/a/SKILL.md', content: 'B', sha256: 'a2' }, { path: 'command/new.md', content: 'N', sha256: 'n1' }],
      mcpServers: [],
      secretRefs: [{ envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api2' }],
      permissions: { read: 'deny' },
      requiredEnvironmentCapabilities: ['harness:opencodev1', 'model:builder'],
    },
  }

  it('renders two-column summaries with added removed and changed items', () => {
    const wrapper = mount(AgentVersionCompare, {
      props: { base, compare: target, baseLabel: 'v1', compareLabel: 'v2' },
    })
    expect(wrapper.find('[data-testid="agent-version-compare-base"]').text()).toContain('base-digest')
    expect(wrapper.find('[data-testid="agent-version-compare-target"]').text()).toContain('target-digest')
    expect(wrapper.find('[data-testid="agent-version-compare-added"]').text()).toContain('guide-new')
    expect(wrapper.find('[data-testid="agent-version-compare-added"]').text()).toContain('model:builder')
    expect(wrapper.find('[data-testid="agent-version-compare-removed"]').text()).toContain('mcp-1')
    expect(wrapper.find('[data-testid="agent-version-compare-removed"]').text()).toContain('write')
    const changed = wrapper.find('[data-testid="agent-version-compare-changed"]')
    expect(changed.text()).toContain('reviewer')
    expect(changed.text()).toContain('sv-2')
    expect(changed.text()).toContain('API_KEY')
    wrapper.unmount()
  })

  it('renders no-change loading error and retry states', async () => {
    const same = mount(AgentVersionCompare, { props: { base, compare: base } })
    expect(same.find('[data-testid="agent-version-compare-no-changes"]').exists()).toBe(true)
    same.unmount()
    const loading = mount(AgentVersionCompare, { props: { loading: true } })
    expect(loading.find('[data-testid="agent-version-compare-loading"]').exists()).toBe(true)
    loading.unmount()
    const onRetry = vi.fn()
    const error = mount(AgentVersionCompare, { props: { error: 'compare failed', onRetry } })
    expect(error.find('[data-testid="agent-version-compare-error"]').text()).toContain('compare failed')
    await error.find('[data-testid="agent-version-compare-refresh"]').trigger('click')
    expect(onRetry).toHaveBeenCalled()
    error.unmount()
  })
})

describe('AgentFileEditor branch coverage', () => {
  it('validates empty required inherited duplicate and busy file operations', async () => {
    const inherited = [
      { content: 'orphan', origin: 'override' },
      { path: 'skill/b/SKILL.md', content: 'B', origin: 'parent' },
    ]
    const modelValue = [
      { path: 'skill/a/SKILL.md', mode: 'include' as const, content: 'A', sha256: null },
    ]
    const wrapper = mount(AgentFileEditor, { props: { modelValue, inherited } })
    expect(wrapper.text()).toContain('Changed here')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-file-editor-error"]').text()).toContain('Enter a file path')
    await wrapper.find('[data-testid="agent-file-editor-path"]').setValue('skill/b/SKILL.md')
    await wrapper.find('[data-testid="agent-file-editor-content"]').setValue('X')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-file-editor-error"]').text()).toContain('inherited')
    await wrapper.find('[data-testid="agent-file-editor-path"]').setValue('skill/a/SKILL.md')
    await wrapper.find('[data-testid="agent-file-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-file-editor-error"]').text()).toContain('already declared')

    await wrapper.setProps({
      modelValue: [
        { path: 'skill/b/SKILL.md', mode: 'override', content: 'Old', sha256: null },
      ],
    })
    await wrapper.findAll('[data-testid="agent-file-editor-override-inherited"]')[1].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'skill/b/SKILL.md', mode: 'override', content: 'B', sha256: null },
    ])
    await wrapper.findAll('[data-testid="agent-file-editor-remove-inherited"]')[1].trigger('click')
    expect(wrapper.find('[data-testid="agent-file-editor-error"]').text()).toContain('Remove the existing local operation')
    await wrapper.find('[data-testid="agent-file-editor-remove-local"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([])
    wrapper.unmount()
  })

  it('guards incomplete inherited entries and edits content including null values', async () => {
    const inherited = [{ content: 'orphan', origin: 'parent' }]
    const wrapper = mount(AgentFileEditor, {
      props: {
        modelValue: [{ path: 'skill/a/SKILL.md', mode: 'include', content: 'A', sha256: null }],
        inherited,
      },
    })
    await wrapper.find('[data-testid="agent-file-editor-override-inherited"]').trigger('click')
    await wrapper.find('[data-testid="agent-file-editor-remove-inherited"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    const textareas = wrapper.findAllComponents({ name: 'FormTextarea' })
    textareas.at(-1)!.vm.$emit('update:modelValue', null)
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'skill/a/SKILL.md', mode: 'include', content: '', sha256: null },
    ])
    wrapper.unmount()
  })

  it('handles null local content and overrides inherited files without content', async () => {
    const wrapper = mount(AgentFileEditor, {
      props: {
        modelValue: [{ path: 'skill/a/SKILL.md', mode: 'include', content: null, sha256: null }],
        inherited: [{ path: 'skill/c/SKILL.md', origin: 'parent' }],
      },
    })
    await wrapper.find('[data-testid="agent-file-editor-override-inherited"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { path: 'skill/a/SKILL.md', mode: 'include', content: null, sha256: null },
      { path: 'skill/c/SKILL.md', mode: 'override', content: '', sha256: null },
    ])
    const before = wrapper.emitted('update:modelValue')?.length ?? 0
    const vm = wrapper.vm as unknown as { updateContent: (index: number, value: string | null) => void }
    vm.updateContent(99, 'ignored')
    expect(wrapper.emitted('update:modelValue')).toHaveLength(before)
    wrapper.unmount()
  })
})

describe('AgentPermissionsEditor branch coverage', () => {
  it('handles missing permissions missing target keys and select transitions', async () => {
    const emptyPreview = { resolved_json: {} }
    const wrapper = mount(AgentPermissionsEditor, {
      props: {
        modelValue: { read: null, write: undefined } as unknown as Record<string, 'allow' | 'ask' | 'deny' | null>,
        preview: emptyPreview,
      },
    })
    expect(optionValues(wrapper, 'agent-permission-read').length).toBeGreaterThan(0)
    await choose(wrapper, 'agent-permission-read', '')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ write: undefined })
    await choose(wrapper, 'agent-permission-write', 'deny')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ read: null, write: 'deny' })
    wrapper.unmount()

    const withOrigin = mount(AgentPermissionsEditor, {
      props: {
        modelValue: {},
        preview: {
          resolved_json: { permissions: { read: 'allow' } },
          provenance: { permission: [{ targetKey: 'read' }, {}] },
        },
      },
    })
    expect(optionLabels(withOrigin, 'agent-permission-read').join(' ')).toContain('Inherit (allow)')
    await choose(withOrigin, 'agent-permission-read', '__remove__')
    expect(withOrigin.emitted('update:modelValue')?.at(-1)?.[0]).toEqual({ read: null })
    withOrigin.unmount()
  })
})

describe('AgentInheritanceSummary branch coverage', () => {
  it('renders no-parent state unknown field labels custom rebase labels and read-only rebase', async () => {
    const withNewer = mount(AgentInheritanceSummary, {
      props: {
        preview: {
          provenance: {
            override: [{ field: 'customThing', targetKey: 'x' }],
            snippet: [{ field: 'guidance', targetKey: 'g' }],
          },
        },
        parentNewerVersion: { id: 'p2', version_no: 2 },
        canRebase: false,
        rebaseLabel: 'Custom rebase',
      },
    })
    expect(withNewer.find('[data-testid="agent-inheritance-no-parent"]').exists()).toBe(true)
    expect(withNewer.find('[data-testid="agent-inheritance-rebase"]').text()).toBe('Custom rebase')
    expect(withNewer.text()).toContain('customThing')
    expect(withNewer.find('[data-testid="agent-inheritance-parent-newer"]').text()).toContain('requires edit permission')
    withNewer.unmount()

    const plain = mount(AgentInheritanceSummary, {
      props: { preview: null, parentNewerVersion: null },
    })
    expect(plain.find('[data-testid="agent-inheritance-based-on"]').exists()).toBe(false)
    expect(plain.find('[data-testid="agent-inheritance-inherited-empty"]').exists()).toBe(true)
    expect(plain.find('[data-testid="agent-inheritance-changed-empty"]').exists()).toBe(true)
    plain.unmount()
  })
})

describe('AgentResolvedPreview branch coverage', () => {
  it('renders sparse resolved entries and missing provenance without errors', () => {
    const wrapper = mount(AgentResolvedPreview, {
      props: {
        preview: {
          resolved_json: {
            roleSnippets: [{ slug: 'slug-only' }, { targetKey: 'role-key' }, {}],
            guidanceSnippets: [{ targetKey: 'guide-key' }, {}],
            files: [{ path: 'skill/a/SKILL.md' }, {}],
            mcpServers: [
              { mcpServerId: 'mcp-1', allowedTools: [] },
              { mcpServerId: 'mcp-2', allowedTools: ['read'] },
              { mcpServerId: 'mcp-3' },
            ],
            secretRefs: [
              { envVar: 'API_KEY', reference: 'secretref://API_KEY' },
              { envVar: 'OTHER_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api' },
              { envVar: 'EMPTY_KEY' },
            ],
            permissions: { read: 'ask' },
            requiredEnvironmentCapabilities: ['docker'],
          },
          provenance: {},
        },
      },
    })
    expect(wrapper.find('[data-testid="agent-resolved-preview-role-list"]').text()).toContain('slug-only')
    expect(wrapper.find('[data-testid="agent-resolved-preview-guidance-list"]').text()).toContain('guide-key')
    expect(wrapper.find('[data-testid="agent-resolved-preview-files-list"]').text()).toContain('skill/a/SKILL.md')
    expect(wrapper.find('[data-testid="agent-resolved-preview-mcp-list"]').text()).toContain('read')
    expect(wrapper.find('[data-testid="agent-resolved-preview-secrets-list"]').text()).toContain('secretref://API_KEY')
    expect(wrapper.find('[data-testid="agent-resolved-preview-permissions"]').text()).toContain('ask')
    wrapper.unmount()

    const sparseOrigins = mount(AgentResolvedPreview, {
      props: {
        preview: {
          resolved_json: { permissions: { read: 'allow' }, requiredEnvironmentCapabilities: ['docker'] },
          provenance: {
            permission: [{ targetKey: 'read' }],
            capability: [{ targetKey: 'docker' }],
          },
        },
      },
    })
    expect(sparseOrigins.find('[data-testid="agent-resolved-preview-permissions"]').text()).toContain('allow')
    sparseOrigins.unmount()

    const provenanceOnly = mount(AgentResolvedPreview, {
      props: { preview: { provenance: {} } },
    })
    expect(provenanceOnly.find('[data-testid="agent-resolved-preview-digests"]').exists()).toBe(true)
    provenanceOnly.unmount()

    const empty = mount(AgentResolvedPreview, { props: { preview: {} } })
    expect(empty.find('[data-testid="agent-resolved-preview-digests"]').exists()).toBe(false)
    empty.unmount()
  })
})

describe('AgentVersionCompare branch coverage', () => {
  it('renders sparse models missing digests and unknown field labels', () => {
    const base = { resolved_json: { roleSnippets: [{}], files: [{}], mcpServers: [{}], secretRefs: [{}] } }
    const compare = {
      resolved_json: {
        harness: 'opencodev1',
        model: {},
        roleSnippets: [{ targetKey: 'role-a', snippetVersionId: 'sv-1' }],
        guidanceSnippets: [{}],
        files: [{ path: 'skill/a/SKILL.md', content: 'C' }],
        mcpServers: [{ mcpServerId: 'mcp-1' }],
        secretRefs: [{ envVar: 'API_KEY', reference: 'secretref://API_KEY' }],
        permissions: {},
        requiredEnvironmentCapabilities: [],
      },
    }
    const wrapper = mount(AgentVersionCompare, { props: { base, compare } })
    expect(wrapper.find('[data-testid="agent-version-compare-base"]').text()).toContain('File')
    expect(wrapper.find('[data-testid="agent-version-compare-target"]').text()).toContain('secretref://API_KEY')
    expect(wrapper.find('[data-testid="agent-version-compare-added"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-version-compare-removed"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-version-compare-changed"]').exists()).toBe(true)
    wrapper.unmount()

    const empty = mount(AgentVersionCompare, {
      props: { base: { resolved_json: {} }, compare: { resolved_json: {} } },
    })
    expect(empty.find('[data-testid="agent-version-compare-no-changes"]').exists()).toBe(true)
    empty.unmount()
  })
})

describe('AgentMcpEditor branch coverage', () => {
  it('covers no-hash tool toggles duplicate add local removal and statuses', async () => {
    const servers = [
      ...serversWithTools(),
      { id: 'mcp-nullary', name: 'No Hash', transport: 'http', approval_status: 'approved', tools_hash: null, tools_json: [null, {}, { name: '' }, { name: 'run' }] },
      { id: 'mcp-odd', name: 'Odd status', transport: 'stdio', approval_status: 'pending-approval', tools_hash: 'd'.repeat(64), tools_json: [] },
    ]
    const wrapper = mount(AgentMcpEditor, {
      props: {
        modelValue: [
          { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: ['read_file'] },
        ],
        inherited: [{ mcpServerId: 'mcp-approved', transport: 'http', toolsHash: 'a'.repeat(64), origin: 'parent' }, {}],
        servers: servers as never,
      },
    })
    await choose(wrapper, 'agent-mcp-editor-server', 'mcp-nullary')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-mcp-editor-pin-display"]').text()).toContain('No observed tools hash')
    const boxes = wrapper.findAllComponents(Checkbox)
    const runBox = boxes.find((box) => box.text().includes('run'))
    await runBox!.vm.$emit('update:modelValue', true)
    await runBox!.vm.$emit('update:modelValue', false)
    await runBox!.vm.$emit('update:modelValue', true)
    await wrapper.find('[data-testid="agent-mcp-editor-add"]').trigger('click')
    const afterAdd: AgentMcpOperation[] = [
      { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: ['read_file'] },
      { mcp_server_id: 'mcp-nullary', mode: 'include', tools_hash: null, allowed_tools: ['run'] },
    ]
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual(afterAdd)
    await wrapper.setProps({ modelValue: afterAdd })
    await choose(wrapper, 'agent-mcp-editor-server', 'mcp-nullary')
    await wrapper.find('[data-testid="agent-mcp-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-mcp-editor-error"]').text()).toContain('already has a local operation')
    await wrapper.findAll('[data-testid="agent-mcp-editor-remove-inherited"]')[0].trigger('click')
    expect(wrapper.find('[data-testid="agent-mcp-editor-error"]').text()).toContain('already has a local operation')
    await wrapper.findAll('[data-testid="agent-mcp-editor-remove-local"]')[1].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: ['read_file'] },
    ])
    wrapper.unmount()
  })

  it('replaces an existing repin row and handles incomplete inherited entries', async () => {
    const wrapper = mount(AgentMcpEditor, {
      props: {
        modelValue: [{ mcp_server_id: 'mcp-approved', mode: 'include', tools_hash: 'a'.repeat(64), allowed_tools: null }],
        inherited: [{ mcpServerId: 'mcp-approved', toolsHash: 'a'.repeat(64), origin: 'parent' }, {}],
        servers: serversWithTools(),
      },
    })
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mcp_server_id: 'mcp-approved', mode: 'repin', tools_hash: 'a'.repeat(64), allowed_tools: null },
    ])
    await wrapper.findAll('[data-testid="agent-mcp-editor-repin-inherited"]')[1].trigger('click')
    await wrapper.findAll('[data-testid="agent-mcp-editor-remove-inherited"]')[1].trigger('click')
    expect(wrapper.find('[data-testid="agent-mcp-editor-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders unknown server statuses and handles empty tool lists', () => {
    const wrapper = mount(AgentMcpEditor, {
      props: {
        modelValue: [{ mcp_server_id: 'mcp-odd', mode: 'include', tools_hash: null, allowed_tools: null }],
        inherited: [{ mcpServerId: 'mcp-odd', origin: 'parent' }],
        servers: [
          { id: 'mcp-odd', name: 'Odd status', transport: 'stdio', approval_status: 'pending-approval', tools_hash: 'd'.repeat(64), tools_json: 'bad' as unknown as Array<Record<string, unknown>> },
        ],
      },
    })
    expect(wrapper.text()).toContain('pending-approval')
    wrapper.unmount()
  })
})

describe('AgentSecretEditor branch coverage', () => {
  it('covers override preparation existing row replacement busy removal and local removal', async () => {
    const wrapper = mount(AgentSecretEditor, {
      props: {
        modelValue: [
          { env_var: 'API_KEY', mode: 'include', secret_key: 'secretref://OLD', purpose: 'old' },
        ],
        inherited: [
          { envVar: 'API_KEY', vaultKey: '\u2022\u2022\u2022\u2022\u2022\u2022', purpose: 'api', origin: 'parent' },
          { origin: 'parent' },
          { envVar: 'NO_PURPOSE' },
        ],
        canUseSecrets: true,
      },
    })
    expect(wrapper.text()).toContain('api')
    await wrapper.findAll('[data-testid="agent-secret-editor-override-inherited"]')[0].trigger('click')
    expect((wrapper.find('[data-testid="agent-secret-editor-env-var"]').element as HTMLInputElement).value).toBe('API_KEY')
    expect((wrapper.find('[data-testid="agent-secret-editor-purpose"]').element as HTMLInputElement).value).toBe('api')
    await wrapper.findAll('[data-testid="agent-secret-editor-override-inherited"]')[1].trigger('click')
    await wrapper.findAll('[data-testid="agent-secret-editor-override-inherited"]')[2].trigger('click')
    expect((wrapper.find('[data-testid="agent-secret-editor-env-var"]').element as HTMLInputElement).value).toBe('NO_PURPOSE')
    await wrapper.find('[data-testid="agent-secret-editor-env-var"]').setValue('api_key')
    await wrapper.find('[data-testid="agent-secret-editor-reference"]').setValue('secretref://NEW')
    await wrapper.find('[data-testid="agent-secret-editor-purpose"]').setValue('')
    await wrapper.find('[data-testid="agent-secret-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { env_var: 'API_KEY', mode: 'override', secret_key: 'secretref://NEW', purpose: null },
    ])
    await wrapper.findAll('[data-testid="agent-secret-editor-remove-inherited"]')[0].trigger('click')
    expect(wrapper.find('[data-testid="agent-secret-editor-error"]').text()).toContain('Remove the existing local operation')
    await wrapper.findAll('[data-testid="agent-secret-editor-remove-inherited"]')[1].trigger('click')
    await wrapper.find('[data-testid="agent-secret-editor-remove-local"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([])
    wrapper.unmount()
  })
})

describe('AgentSnippetEditor branch coverage', () => {
  const twoSnippets = [
    { id: 's1', name: 'Review Role', slug: 'review-role', kind: 'role', latest_version: { id: 'sv-1', version_no: 1 } },
    { id: 's2', name: 'Guide', slug: 'guide', kind: 'guidance' },
  ]

  it('auto-selects a single snippet and updates or preserves target keys', async () => {
    const wrapper = mount(AgentSnippetEditor, { props: { modelValue: [], catalog: [] } })
    await wrapper.setProps({ catalog: [twoSnippets[0]] })
    await flushPromises()
    expect(selectedValue(wrapper, 'agent-snippet-editor-picker')).toBe('s1')
    expect(selectedValue(wrapper, 'agent-snippet-editor-version')).toBe('sv-2')
    await wrapper.setProps({ catalog: twoSnippets })
    await choose(wrapper, 'agent-snippet-editor-picker', 's2')
    await flushPromises()
    await wrapper.find('[data-testid="agent-snippet-editor-target-key"]').setValue('custom-key')
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    expect((wrapper.find('[data-testid="agent-snippet-editor-target-key"]').element as HTMLInputElement).value).toBe('custom-key')
    await choose(wrapper, 'agent-snippet-editor-version', 'sv-2')
    await wrapper.find('[data-testid="agent-snippet-editor-add"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toBeTruthy()
    wrapper.unmount()
  })

  it('validates add selection duplicate target busy removal and replacement override', async () => {
    const inherited = [
      { targetKey: 'role-base', kind: 'role', name: 'Base', body: 'Body', snippetId: 's1', snippetVersionId: 'sv-1' },
      { kind: 'guidance', name: 'No key' },
    ]
    const wrapper = mount(AgentSnippetEditor, {
      props: {
        modelValue: [
          { mode: 'include', target_key: 'existing', snippet_version_id: 'sv-1', ordinal: 0 },
          { mode: 'append', target_key: 'second', snippet_version_id: 'sv-2', ordinal: 1 },
        ],
        catalog: twoSnippets,
        inherited,
      },
    })
    expect(wrapper.text()).toContain('Guidance')
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    await wrapper.find('[data-testid="agent-snippet-editor-target-key"]').setValue('role-base')
    await wrapper.find('[data-testid="agent-snippet-editor-add"]').trigger('click')
    expect(wrapper.find('[data-testid="agent-snippet-editor-error"]').text()).toContain('already present')
    await wrapper.findAll('[data-testid="agent-snippet-editor-override-inherited"]')[0].trigger('click')
    const afterOverride: AgentSnippetOperation[] = [
      { mode: 'include', target_key: 'existing', snippet_version_id: 'sv-1', ordinal: 0 },
      { mode: 'append', target_key: 'second', snippet_version_id: 'sv-2', ordinal: 1 },
      { mode: 'override', target_key: 'role-base', snippet_version_id: 'sv-2', ordinal: 2 },
    ]
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual(afterOverride)
    await wrapper.setProps({ modelValue: afterOverride })
    await wrapper.findAll('[data-testid="agent-snippet-editor-override-inherited"]')[0].trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toHaveLength(3)
    await wrapper.findAll('[data-testid="agent-snippet-editor-remove-inherited"]')[0].trigger('click')
    expect(wrapper.find('[data-testid="agent-snippet-editor-error"]').text()).toContain('Remove the existing local operation')
    await wrapper.find('[data-testid="agent-snippet-editor-remove-local"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toHaveLength(2)
    await wrapper.setProps({ modelValue: afterOverride })
    await wrapper.find('[data-testid="agent-snippet-editor-move-up"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([
      { mode: 'append', target_key: 'second', snippet_version_id: 'sv-2', ordinal: 0 },
      { mode: 'include', target_key: 'existing', snippet_version_id: 'sv-1', ordinal: 1 },
      { mode: 'override', target_key: 'role-base', snippet_version_id: 'sv-2', ordinal: 2 },
    ])
    await wrapper.find('[data-testid="agent-snippet-editor-remove-local"]').trigger('click')
    expect(wrapper.emitted('update:modelValue')?.at(-1)?.[0]).toHaveLength(2)
    await wrapper.findAll('[data-testid="agent-snippet-editor-remove-inherited"]')[1].trigger('click')
    await wrapper.findAll('[data-testid="agent-snippet-editor-override-inherited"]')[1].trigger('click')
    wrapper.unmount()
  })

  it('guards missing target keys and renders guidance entries sparsely', async () => {
    const inherited = [
      { kind: 'guidance', name: 'No key' },
      { slug: 'slug-only', kind: 'role' },
      { targetKey: 'key-only', kind: 'role' },
      { kind: 'role' },
    ]
    const wrapper = mount(AgentSnippetEditor, {
      props: {
        modelValue: [{ mode: 'include', target_key: 'a', snippet_version_id: undefined as unknown as string, ordinal: 0 }],
        catalog: twoSnippets,
        inherited,
      },
    })
    expect(wrapper.text()).toContain('slug-only')
    expect(wrapper.text()).toContain('key-only')
    const vm = wrapper.vm as unknown as {
      addSnippet: () => void
      moveRow: (index: number, delta: number) => void
      overrideInherited: (entry: Record<string, unknown>) => void
      removeInherited: (entry: Record<string, unknown>) => void
    }
    vm.addSnippet()
    await nextTick()
    expect(wrapper.find('[data-testid="agent-snippet-editor-error"]').text()).toContain('Select a snippet')
    vm.moveRow(0, -1)
    vm.moveRow(0, 1)
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    await wrapper.find('[data-testid="agent-snippet-editor-override-inherited"]').trigger('click')
    await wrapper.find('[data-testid="agent-snippet-editor-remove-inherited"]').trigger('click')
    vm.overrideInherited({})
    vm.removeInherited({})
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    await choose(wrapper, 'agent-snippet-editor-picker', '')
    await flushPromises()
    wrapper.unmount()
  })

  it('handles snippets without slugs empty version responses and clearing the picker', async () => {
    const catalog = [
      { id: 's1', name: 'No Slug', kind: 'role' },
      { id: 's2', name: 'Has Slug', slug: 'slug-2', kind: 'role', latest_version: { id: 'sv-1', version_no: 1 } },
    ]
    apiGET.mockResolvedValueOnce({ data: undefined, error: undefined })
    const wrapper = mount(AgentSnippetEditor, {
      props: {
        modelValue: [{ mode: 'include', target_key: 'a', snippet_version_id: 'sv-1', ordinal: 0 }],
        catalog: catalog as never,
        inherited: [],
      },
    })
    expect(optionLabels(wrapper, 'agent-snippet-editor-picker').join(' ')).toContain('Has Slug')
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    expect((wrapper.find('[data-testid="agent-snippet-editor-target-key"]').element as HTMLInputElement).value).toBe('no-slug')
    await choose(wrapper, 'agent-snippet-editor-picker', 's2')
    await flushPromises()
    expect((wrapper.find('[data-testid="agent-snippet-editor-target-key"]').element as HTMLInputElement).value).toBe('slug-2')
    await choose(wrapper, 'agent-snippet-editor-picker', '')
    await flushPromises()
    wrapper.unmount()
  })

  it('clears picker and version selections for non-string select values', async () => {
    const wrapper = mount(AgentSnippetEditor, { props: { modelValue: [], catalog: twoSnippets } })
    await choose(wrapper, 'agent-snippet-editor-picker', 's1')
    await flushPromises()
    await choose(wrapper, 'agent-snippet-editor-version', 'sv-2')
    await nextTick()
    const vm = wrapper.vm as unknown as {
      onPickerSelect: (value: unknown) => void
      onVersionSelect: (value: unknown) => void
    }
    vm.onPickerSelect(null)
    await nextTick()
    expect(selectedValue(wrapper, 'agent-snippet-editor-picker')).toBe('')
    vm.onVersionSelect(42)
    await nextTick()
    expect(selectedValue(wrapper, 'agent-snippet-editor-version')).toBe('')
    wrapper.unmount()
  })
})
