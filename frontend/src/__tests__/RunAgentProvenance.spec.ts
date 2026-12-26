import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import RunAgentProvenance from '../components/runs/RunAgentProvenance.vue'
import {
  agentDisplayName,
  agentVersionLabel,
  agentVersionLink,
  isKnownBootstrapStage,
  isSafeHttpUrl,
  shortDigest,
  type AgentPinProvenance,
  type RunAgentProvenance as RunAgentProvenanceData,
} from '../components/runs/agentProvenance'

const NODE_ID = '11111111-1111-4111-8111-111111111111'
const AGENT_ID = '22222222-2222-4222-8222-222222222222'
const VERSION_ID = '33333333-3333-4333-8333-333333333333'

function pin(overrides: Partial<AgentPinProvenance> = {}): AgentPinProvenance {
  const base = {
    node_id: NODE_ID,
    agent_id: AGENT_ID,
    agent_name: 'PR Reviewer',
    agent_version_id: VERSION_ID,
    agent_version_no: 3,
    parent_version_id: '44444444-4444-4444-8444-444444444444',
    kind: 'harness',
    harness: 'opencodev1',
    model_class: 'builder',
    model_id: 'router/builder',
    bootstrap_version_requirement: 'farna-bootstrapper>=0.5.1',
    bootstrap_target: 'opencodev1',
    resolved_digest: 'a'.repeat(64),
    bundle_digest: 'b'.repeat(64),
    capabilities: ['harness:opencodev1'],
    snippets: [{ field: 'role', target_key: 'role.review', snippet_version_id: 'sv-1', slug: 'reviewer', body_sha256: 'd'.repeat(64) }],
    files: [{ path: 'skills/review/SKILL.md', sha256: 'e'.repeat(64) }],
    mcp_servers: [{ mcp_server_id: 'mcp-1', tools_hash: 'f'.repeat(64), allowed_tools: ['read'] }],
    environment_profile_id: '55555555-5555-4555-8555-555555555555',
    environment_profile_scope_source: 'node',
    environment_profile_runtime_digest: 'c'.repeat(64),
    provenance_class: 'derived',
    secret_refs: [{ env_var: 'API_KEY', reference: 'secretref://leaked-vault-key' }],
    ...overrides,
  }
  return base as AgentPinProvenance
}

function provenance(overrides: Partial<RunAgentProvenanceData> = {}): RunAgentProvenanceData {
  return {
    schema_version: 1,
    pins: [pin()],
    observed: {
      provenance_class: 'observed',
      run_status: 'failed',
      error_code: 'bootstrap.digest_mismatch',
      bootstrap_outcome: 'failed',
      bootstrap_failure: { code: 'bootstrap.digest_mismatch', stage: 'bootstrap' },
      exit_codes: [{ node_id: NODE_ID, exit_code: 78 }],
    },
    reported: {
      provenance_class: 'reported',
      author: 'agent',
      outputs: [
        {
          node_id: NODE_ID,
          status: 'complete',
          summary: 'Opened a pull request',
          pr_url: 'https://github.com/farnalabs/farna-control/pull/1',
        },
      ],
    },
    ...overrides,
  }
}

function mountWith(data: RunAgentProvenanceData, nodeLabels: Record<string, string> = {}, canViewAgentVersion = true) {
  return mount(RunAgentProvenance, { props: { provenance: data, nodeLabels, canViewAgentVersion } })
}

describe('RunAgentProvenance (FAR-3530)', () => {
  it('renders derived observed and reported provenance in separate blocks', () => {
    const wrapper = mountWith(provenance(), { [NODE_ID]: 'Review node' })

    expect(wrapper.get('[data-testid="run-agent-provenance"]').attributes('aria-live')).toBeUndefined()
    expect(wrapper.get('[data-testid="run-agent-provenance-run-status"]').attributes('aria-live')).toBe('polite')
    expect(wrapper.get('[data-testid="run-agent-provenance-pin"]').attributes('data-provenance-class')).toBe('derived')
    expect(wrapper.get('[data-testid="run-agent-provenance-observed"]').attributes('data-provenance-class')).toBe('observed')
    expect(wrapper.get('[data-testid="run-agent-provenance-reported"]').attributes('data-provenance-class')).toBe('reported')

    const row = wrapper.get('[data-testid="run-agent-provenance-pin"]')
    expect(row.text()).toContain('PR Reviewer')
    expect(row.text()).toContain('v3')
    expect(row.text()).toContain('Review node')
    expect(row.text()).toContain('opencodev1')
    expect(row.text()).toContain('router/builder')
    expect(row.text()).toContain('farna-bootstrapper>=0.5.1')
    expect(row.get('[data-testid="run-agent-provenance-resolved-digest"] dd').attributes('title')).toBe('a'.repeat(64))
    expect(row.get('[data-testid="run-agent-provenance-bundle-digest"] dd').attributes('title')).toBe('b'.repeat(64))
    expect(row.text()).toContain('55555555-5555-4555-8555-555555555555')
    expect(row.text()).toContain('role.review')
    expect(row.text()).toContain('skills/review/SKILL.md')
    expect(row.text()).toContain('mcp-1')

    const observed = wrapper.get('[data-testid="run-agent-provenance-observed"]')
    expect(observed.text()).toContain('failed')
    expect(observed.get('[data-testid="run-agent-provenance-bootstrap-code"]').text()).toBe('bootstrap.digest_mismatch')
    expect(observed.get('[data-testid="run-agent-provenance-bootstrap-stage"]').text()).toContain('Bootstrapper')
    expect(observed.get('[data-testid="run-agent-provenance-exit-code"]').text()).toContain('78')

    const reported = wrapper.get('[data-testid="run-agent-provenance-reported"]')
    expect(reported.text()).toContain('Opened a pull request')
    expect(reported.text()).toContain('complete')
    expect(reported.get('[data-testid="run-agent-provenance-pr-link"]').attributes('href')).toBe(
      'https://github.com/farnalabs/farna-control/pull/1',
    )
    expect(wrapper.text()).not.toContain('secretref')
    expect(wrapper.text()).not.toContain('leaked-vault-key')
  })

  it('never styles agent reported output as observed', () => {
    const wrapper = mountWith(provenance())

    const reported = wrapper.get('[data-testid="run-agent-provenance-reported"]')
    const observed = wrapper.get('[data-testid="run-agent-provenance-observed"]')
    expect(reported.attributes('data-provenance-class')).toBe('reported')
    expect(reported.find('[data-provenance-class="observed"]').exists()).toBe(false)
    expect(reported.get('[data-testid="run-agent-provenance-reported-badge"]').classes()).toContain('bg-warning/10')
    expect(observed.get('[data-testid="run-agent-provenance-observed-badge"]').classes()).toContain('bg-info/10')
    expect(wrapper.get('[data-testid="run-agent-provenance-derived-badge"]').classes()).toContain('bg-primary/10')
    expect(reported.text()).toContain('Reported, not observed by Farna Control')
    expect(wrapper.get('[data-testid="run-agent-provenance-reported-output"]').attributes('data-provenance-class')).toBeUndefined()
  })

  it('links to the exact version read view and shows the version id', () => {
    const wrapper = mountWith(provenance())

    const link = wrapper.get('[data-testid="run-agent-provenance-agent-link"]')
    expect(link.attributes('href')).toBe(`/agents/${AGENT_ID}/versions?version=${VERSION_ID}`)
    expect(link.attributes('aria-label')).toBe('Open agent PR Reviewer version v3')
    expect(wrapper.get('[data-testid="run-agent-provenance-agent-version"]').attributes('title')).toBe(VERSION_ID)
    expect(wrapper.get('[data-testid="run-agent-provenance-agent-version-id"]').text()).toContain(VERSION_ID)
  })

  it('hides the agent version link when the viewer cannot access the destination', () => {
    const wrapper = mountWith(provenance(), {}, false)

    expect(wrapper.find('[data-testid="run-agent-provenance-agent-link"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="run-agent-provenance-pin"]').text()).toContain('PR Reviewer')
  })

  it('shows the typed bootstrap failure code and stage for a fetch failure', () => {
    const wrapper = mountWith(
      provenance({
        observed: {
          provenance_class: 'observed',
          run_status: 'failed',
          error_code: 'agent_bundle.digest_mismatch',
          bootstrap_outcome: 'failed',
          bootstrap_failure: { code: 'agent_bundle.digest_mismatch', stage: 'fetch' },
          exit_codes: [],
        },
      }),
    )

    const failure = wrapper.get('[data-testid="run-agent-provenance-bootstrap-failure"]')
    expect(failure.get('[data-testid="run-agent-provenance-bootstrap-code"]').text()).toBe('agent_bundle.digest_mismatch')
    expect(failure.get('[data-testid="run-agent-provenance-bootstrap-stage"]').text()).toContain('Bundle fetch')
    expect(wrapper.find('[data-testid="run-agent-provenance-exit-none"]').exists()).toBe(true)
  })

  it('keeps an unknown bootstrap stage raw and shows the no-failure state when absent', () => {
    const unknown = mountWith(
      provenance({
        observed: {
          provenance_class: 'observed',
          run_status: 'failed',
          error_code: 'bootstrap.future_stage',
          bootstrap_outcome: 'failed',
          bootstrap_failure: { code: 'bootstrap.future_stage', stage: 'mystery' },
          exit_codes: [],
        },
      }),
    )
    expect(unknown.get('[data-testid="run-agent-provenance-bootstrap-stage"]').text()).toContain('mystery')

    const none = mountWith(
      provenance({
        observed: {
          provenance_class: 'observed',
          run_status: 'complete',
          error_code: null,
          bootstrap_outcome: null,
          bootstrap_failure: null,
          exit_codes: [],
        },
        reported: { provenance_class: 'reported', author: 'agent', outputs: [] },
      }),
    )
    expect(none.find('[data-testid="run-agent-provenance-bootstrap-none"]').exists()).toBe(true)
    expect(none.find('[data-testid="run-agent-provenance-reported-none"]').exists()).toBe(true)
    expect(none.get('[data-testid="run-agent-provenance-run-status"]').text()).toContain('complete')
  })

  it('renders agent-reported unsafe URLs as plain text and safe URLs as noopener links', () => {
    const unsafe = mountWith(
      provenance({
        reported: {
          provenance_class: 'reported',
          author: 'agent',
          outputs: [{ node_id: NODE_ID, pr_url: 'javascript:alert(1)' }],
        },
      }),
    )
    expect(unsafe.find('[data-testid="run-agent-provenance-pr-link"]').exists()).toBe(false)
    expect(unsafe.get('[data-testid="run-agent-provenance-reported-output"]').text()).toContain('javascript:alert(1)')

    const safe = mountWith(provenance())
    const link = safe.get('[data-testid="run-agent-provenance-pr-link"]')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
  })

  it('does not render fields absent from the pin or a version chip without a version number', () => {
    const wrapper = mountWith(
      provenance({
        pins: [
          pin({
            agent_name: null,
            agent_version_no: null,
            parent_version_id: null,
            harness: null,
            bootstrap_target: null,
            bootstrap_version_requirement: null,
            environment_profile_id: null,
            capabilities: [],
            snippets: [],
            files: [],
            mcp_servers: [],
            resolved_digest: null,
            bundle_digest: null,
            kind: null,
            model_id: null,
            model_class: null,
          }),
        ],
      }),
    )

    const row = wrapper.get('[data-testid="run-agent-provenance-pin"]')
    expect(row.find('[data-testid="run-agent-provenance-agent-version"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-kind"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-parent"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-environment-profile"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-snippets"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-files"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-mcp"]').exists()).toBe(false)
    expect(row.find('[data-testid="run-agent-provenance-capabilities"]').exists()).toBe(false)
    expect(row.text()).toContain(AGENT_ID)
    expect(row.get('[data-testid="run-agent-provenance-bundle-digest"]').text()).toContain('—')
  })

  it('tolerates missing observed and reported blocks', () => {
    const wrapper = mountWith({ schema_version: 1, pins: [pin()] })

    expect(wrapper.find('[data-testid="run-agent-provenance-observed"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-agent-provenance-bootstrap-none"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-agent-provenance-reported-none"]').exists()).toBe(true)
  })

  it('falls back for snippets files and mcp servers with missing optional keys', () => {
    const wrapper = mountWith(
      provenance({
        pins: [
          pin({
            snippets: [
              { field: 'role', target_key: 'role.fallback' },
              { field: 'role', snippet_id: 'snippet-fallback' },
              { field: 'role' },
            ],
            files: [
              { sha256: 'e'.repeat(64) },
              { path: 'skills/review/SKILL.md' },
            ],
            mcp_servers: [
              { tools_hash: 'f'.repeat(64), allowed_tools: ['read'] },
              { mcp_server_id: 'mcp-2', allowed_tools: [] },
            ],
          }),
        ],
      }),
    )

    const snippets = wrapper.findAll('[data-testid="run-agent-provenance-snippet"]')
    expect(snippets).toHaveLength(3)
    expect(snippets[0].text()).toContain('role.fallback')
    expect(snippets[1].text()).toContain('snippet-fallback')
    expect(snippets[2].text()).toContain('—')

    const files = wrapper.findAll('[data-testid="run-agent-provenance-file"]')
    expect(files[0].text()).toContain('—')
    expect(files[1].text()).toContain('skills/review/SKILL.md')

    const mcp = wrapper.findAll('[data-testid="run-agent-provenance-mcp-server"]')
    expect(mcp[0].text()).toContain('—')
    expect(mcp[1].text()).toContain('mcp-2')
  })

  it('treats an absent pins list as empty', () => {
    const wrapper = mountWith({ schema_version: 1 } as RunAgentProvenanceData)

    expect(wrapper.findAll('[data-testid="run-agent-provenance-pin"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="run-agent-provenance-pins"]').exists()).toBe(true)
  })
})

describe('agentProvenance helpers (FAR-3530)', () => {
  it('derives display names version labels and links defensively', () => {
    expect(agentDisplayName(pin())).toBe('PR Reviewer')
    expect(agentDisplayName(pin({ agent_name: null }))).toBe(AGENT_ID)
    expect(agentVersionLabel(pin())).toBe('v3')
    expect(agentVersionLabel(pin({ agent_version_no: null }))).toBe('')
    expect(agentVersionLabel(pin({ agent_version_no: 0 }))).toBe('')
    expect(agentVersionLabel(pin({ agent_version_no: 1.5 }))).toBe('')
    expect(agentVersionLink(pin())).toBe(`/agents/${AGENT_ID}/versions?version=${VERSION_ID}`)
  })

  it('shortens digests and validates bootstrap stages and HTTP URLs', () => {
    expect(shortDigest(null)).toBe('—')
    expect(shortDigest('abc')).toBe('abc')
    expect(shortDigest('a'.repeat(64), 8)).toBe('aaaaaaaa…')
    expect(isKnownBootstrapStage('fetch')).toBe(true)
    expect(isKnownBootstrapStage('bootstrap')).toBe(true)
    expect(isKnownBootstrapStage('other')).toBe(false)
    expect(isKnownBootstrapStage(null)).toBe(false)
    expect(isSafeHttpUrl('https://example.com/pr/1')).toBe(true)
    expect(isSafeHttpUrl('http://example.com/pr/1')).toBe(true)
    expect(isSafeHttpUrl('javascript:alert(1)')).toBe(false)
    expect(isSafeHttpUrl('not a url')).toBe(false)
    expect(isSafeHttpUrl(null)).toBe(false)
  })
})
