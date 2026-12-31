import { describe, it, expect, vi } from 'vitest'
import {
  agentConnectorTypes,
  appendCapabilityEntry,
  buildCapabilityScope,
  connectorName,
  connectorNodeFieldTexts,
  ensureConnectorNodeBinding,
  nodeAgent,
  parseConnectorNodeJson,
  removeCapabilityEntry,
  unboundAgentNodeLabels,
} from '../views/pipelineEditorNodeInspector'
import { isPlainRecord, type AgentRecord, type ConnectorRecord, type EditorNode } from '../views/pipelineEditorTypes'

function makeConnector(overrides: Partial<ConnectorRecord> = {}): ConnectorRecord {
  return { id: 'c1', name: 'GitHub', connector_type_id: 'github', ...overrides } as ConnectorRecord
}

function makeAgent(overrides: Partial<AgentRecord> = {}): AgentRecord {
  return {
    id: 'a1',
    connector_type_refs: [{ connector_type: 'github' }, { connector_type: 'notion' }],
    ...overrides,
  } as AgentRecord
}

function makeNode(overrides: Partial<EditorNode> = {}): EditorNode {
  return { id: 'n1', node_type: 'agent', label: 'Node', ...overrides }
}

describe('pipelineEditorNodeInspector', () => {
  describe('connectorName', () => {
    it('returns a dash for a missing binding', () => {
      expect(connectorName(null, [], (id) => id)).toBe('-')
      expect(connectorName(undefined, [makeConnector()], (id) => id)).toBe('-')
    })

    it('resolves a matching connector to its name and binding type', () => {
      const connectors = [makeConnector({ id: 'c9', name: 'Jira', connector_type_id: 'jira' })]
      expect(connectorName({ type: 'jira', instance_id: 'c9' }, connectors, (id) => id)).toBe('Jira (jira)')
    })

    it('falls back to the short id when the connector is not loaded', () => {
      const shortId = vi.fn((id: string) => `short(${id})`)
      expect(connectorName({ type: 'github', instance_id: 'c-missing' }, [], shortId)).toBe('github / short(c-missing)')
      expect(shortId).toHaveBeenCalledWith('c-missing')
    })

    it('returns the bare type when the binding has no instance', () => {
      const shortId = vi.fn((id: string) => id)
      expect(connectorName({ type: 'github', instance_id: '' }, [], shortId)).toBe('github')
      expect(shortId).not.toHaveBeenCalled()
    })
  })

  describe('connectorNodeFieldTexts', () => {
    it('resets both texts to empty objects for a null node', () => {
      expect(connectorNodeFieldTexts(null)).toEqual({ filters: '{}', data: '{}' })
    })

    it('serialises the binding filters and data with two-space indentation', () => {
      const node = makeNode({
        connector_binding: {
          type: 'github',
          instance_id: 'c1',
          operation: 'query',
          filters: { repo: 'farna-control' },
          data: { title: 'Issue' },
        },
      })
      const texts = connectorNodeFieldTexts(node)
      expect(texts.filters).toBe(JSON.stringify({ repo: 'farna-control' }, null, 2))
      expect(texts.data).toBe(JSON.stringify({ title: 'Issue' }, null, 2))
    })

    it('falls back to empty objects when the node binding carries no payloads', () => {
      const node = makeNode({ connector_binding: { type: 'github', instance_id: 'c1', operation: 'query' } })
      expect(connectorNodeFieldTexts(node)).toEqual({ filters: '{}', data: '{}' })
    })
  })

  describe('ensureConnectorNodeBinding', () => {
    it('returns null for a null node', () => {
      expect(ensureConnectorNodeBinding(null)).toBeNull()
    })

    it('creates a query binding skeleton when the node has none', () => {
      const node = makeNode()
      const binding = ensureConnectorNodeBinding(node)
      expect(binding).toEqual({ type: '', instance_id: '', operation: 'query' })
      expect(node.connector_binding).toEqual({ type: '', instance_id: '', operation: 'query' })
    })

    it('replaces a non-object binding with the skeleton', () => {
      const node = makeNode({ connector_binding: 'not-an-object' as never })
      const binding = ensureConnectorNodeBinding(node)
      expect(binding).toEqual({ type: '', instance_id: '', operation: 'query' })
    })

    it('returns the existing binding object unchanged', () => {
      const existing = { type: 'github', instance_id: 'c1', operation: 'write' as const }
      const node = makeNode({ connector_binding: existing })
      expect(ensureConnectorNodeBinding(node)).toBe(existing)
      expect(node.connector_binding).toBe(existing)
    })
  })

  describe('parseConnectorNodeJson', () => {
    it('parses a valid JSON object', () => {
      expect(parseConnectorNodeJson('{"repo":"x"}', isPlainRecord)).toEqual({ ok: true, value: { repo: 'x' } })
    })

    it('treats blank text as an empty object', () => {
      expect(parseConnectorNodeJson('   ', isPlainRecord)).toEqual({ ok: true, value: {} })
    })

    it('reports invalid JSON syntax', () => {
      expect(parseConnectorNodeJson('{oops', isPlainRecord)).toEqual({ ok: false, reason: 'invalid' })
    })

    it('rejects JSON values that are not plain objects', () => {
      expect(parseConnectorNodeJson('[1,2]', isPlainRecord)).toEqual({ ok: false, reason: 'not_object' })
      expect(parseConnectorNodeJson('null', isPlainRecord)).toEqual({ ok: false, reason: 'not_object' })
      expect(parseConnectorNodeJson('"text"', isPlainRecord)).toEqual({ ok: false, reason: 'not_object' })
    })
  })

  describe('nodeAgent', () => {
    it('returns undefined when the node is null or its agent is missing', () => {
      const agents = [makeAgent()]
      expect(nodeAgent(null, agents)).toBeUndefined()
      expect(nodeAgent(makeNode({ agent_id: 'other' }), agents)).toBeUndefined()
    })

    it('returns the agent bound to the node', () => {
      const agent = makeAgent({ id: 'a7' })
      expect(nodeAgent(makeNode({ agent_id: 'a7' }), [makeAgent(), agent])).toBe(agent)
    })
  })

  describe('agentConnectorTypes', () => {
    it('returns an empty set for an undefined agent', () => {
      expect(agentConnectorTypes(undefined).size).toBe(0)
    })

    it('collects unique connector types from the agent refs', () => {
      const agent = makeAgent({
        connector_type_refs: [{ connector_type: 'github' }, { connector_type: 'github' }, { connector_type: 'jira' }],
      })
      expect([...agentConnectorTypes(agent)].sort()).toEqual(['github', 'jira'])
    })

    it('returns an empty set when the agent declares no refs', () => {
      const agent = makeAgent({ connector_type_refs: [] })
      expect(agentConnectorTypes(agent).size).toBe(0)
    })
  })

  describe('buildCapabilityScope', () => {
    it('returns null when every list is empty', () => {
      expect(buildCapabilityScope([], [], [])).toBeNull()
    })

    it('includes only the non-empty lists', () => {
      expect(buildCapabilityScope(['c1'], [], [])).toEqual({ allowed_connectors: ['c1'] })
      expect(buildCapabilityScope([], ['t1'], [])).toEqual({ allowed_tools: ['t1'] })
      expect(buildCapabilityScope([], [], ['ctx'])).toEqual({ context_scope: ['ctx'] })
      expect(buildCapabilityScope(['c1'], ['t1'], ['ctx'])).toEqual({
        allowed_connectors: ['c1'],
        allowed_tools: ['t1'],
        context_scope: ['ctx'],
      })
    })

    it('copies the lists so later source mutation does not change the scope', () => {
      const connectors = ['c1']
      const tools = ['t1']
      const context = ['ctx']
      const scope = buildCapabilityScope(connectors, tools, context)
      connectors.push('c2')
      tools.push('t2')
      context.push('ctx2')
      expect(scope).toEqual({ allowed_connectors: ['c1'], allowed_tools: ['t1'], context_scope: ['ctx'] })
    })
  })

  describe('appendCapabilityEntry', () => {
    it('rejects blank input without changing the list', () => {
      const values = ['t1']
      expect(appendCapabilityEntry(values, '   ')).toBe(false)
      expect(values).toEqual(['t1'])
    })

    it('appends a trimmed new entry and reports success', () => {
      const values: string[] = []
      expect(appendCapabilityEntry(values, '  read_file  ')).toBe(true)
      expect(values).toEqual(['read_file'])
    })

    it('does not duplicate an entry that is already present but still reports success', () => {
      const values = ['t1']
      expect(appendCapabilityEntry(values, 't1')).toBe(true)
      expect(values).toEqual(['t1'])
    })
  })

  describe('removeCapabilityEntry', () => {
    it('removes the matching entry in place', () => {
      const values = ['t1', 't2', 't3']
      removeCapabilityEntry(values, 't2')
      expect(values).toEqual(['t1', 't3'])
    })

    it('leaves the list untouched when the value is absent', () => {
      const values = ['t1']
      removeCapabilityEntry(values, 'missing')
      expect(values).toEqual(['t1'])
    })
  })

  describe('unboundAgentNodeLabels', () => {
    it('returns labels for agent nodes with no agent and falls back to the node id', () => {
      const nodes = [
        makeNode({ id: 'n1', node_type: 'agent', label: 'First', agent_id: null }),
        makeNode({ id: 'n2', node_type: 'agent', label: '', agent_id: undefined }),
        makeNode({ id: 'n3', node_type: 'agent', label: 'Bound', agent_id: 'a1' }),
        makeNode({ id: 'n4', node_type: 'sandbox_agent', label: 'Sandbox' }),
      ]
      expect(unboundAgentNodeLabels(nodes)).toEqual(['First', 'n2'])
    })

    it('returns an empty list when every agent node is bound', () => {
      const nodes = [makeNode({ node_type: 'agent', agent_id: 'a1' })]
      expect(unboundAgentNodeLabels(nodes).length).toBe(0)
    })
  })
})
