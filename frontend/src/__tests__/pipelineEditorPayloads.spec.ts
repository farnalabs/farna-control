import { describe, expect, it } from 'vitest'
import { buildEdgePayload, buildNodePayload, nodeCommandFields } from '../views/pipelineEditorPayloads'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'

const HITL_CONFIG = {
  label: 'Approve',
  description: 'Review before the run continues',
  claim_expiry_minutes: 15,
  human_only: true,
}

describe('nodeCommandFields', () => {
  it('returns an empty object for non-sandbox nodes', () => {
    const agent: EditorNode = { id: 'a1', node_type: 'agent', agent_commands: ['echo ok'] }
    const manual: EditorNode = { id: 'm1', node_type: 'manual', agent_commands: ['echo ok'] }
    expect(nodeCommandFields(agent)).toEqual({})
    expect(nodeCommandFields(manual)).toEqual({})
  })

  it('returns null command fields for a sandbox agent with no commands', () => {
    const node: EditorNode = { id: 's1', node_type: 'sandbox_agent' }
    expect(nodeCommandFields(node)).toEqual({ agent_commands: null, commands_concatenation_string: null })
  })

  it('keeps a custom joiner and filters blank command rows', () => {
    const node: EditorNode = {
      id: 's2',
      node_type: 'sandbox_agent',
      agent_commands: ['echo one', '   ', '', 'echo two'],
      commands_concatenation_string: ' || ',
    }
    expect(nodeCommandFields(node)).toEqual({
      agent_commands: ['echo one', 'echo two'],
      commands_concatenation_string: ' || ',
    })
  })

  it('falls back to the default joiner when the concatenation string is empty', () => {
    const node: EditorNode = {
      id: 's3',
      node_type: 'sandbox_agent',
      agent_commands: ['echo one'],
      commands_concatenation_string: '',
    }
    expect(nodeCommandFields(node)).toEqual({
      agent_commands: ['echo one'],
      commands_concatenation_string: ' && ',
    })
  })
})

describe('buildNodePayload', () => {
  it('buildNodePayload strips view-only keys and preserves model fields', () => {
    const rawNode: EditorNode = {
      id: 'node-1',
      node_type: 'agent',
      position: { x: 1, y: 2 },
      label: 'Builder',
      description: 'Runs the build',
      template_id: 'template-1',
    }
    Object.assign(rawNode, {
      type: 'agent',
      data: { label: 'Builder' },
      selected: true,
      dragging: false,
      dimensions: { width: 100, height: 50 },
      hasCapabilityScope: true,
      model_backend_id: 'backend-1',
      agent_command: 'legacy-scalar',
    })

    const payload = buildNodePayload(rawNode)

    expect(payload).toEqual({
      id: 'node-1',
      node_type: 'agent',
      position: { x: 1, y: 2 },
      label: 'Builder',
      description: 'Runs the build',
      template_id: 'template-1',
    })
  })

  it('defaults the node type to agent when the raw node omits it', () => {
    const rawNode: EditorNode = { id: 'node-2', label: 'Untyped' }
    const payload = buildNodePayload(rawNode)
    expect(payload.node_type).toBe('agent')
  })

  it('layers normalised sandbox command fields onto the payload without mutating the raw node', () => {
    const rawNode: EditorNode = {
      id: 'node-3',
      node_type: 'sandbox_agent',
      agent_commands: ['echo one', '   ', 'echo two'],
      commands_concatenation_string: '',
    }
    const payload = buildNodePayload(rawNode)

    expect(payload.agent_commands).toEqual(['echo one', 'echo two'])
    expect(payload.commands_concatenation_string).toBe(' && ')
    expect(rawNode.agent_commands).toEqual(['echo one', '   ', 'echo two'])
  })
})

describe('buildEdgePayload', () => {
  it('normalises VueFlow aliases and keeps persisted graph metadata', () => {
    const edge: EditorEdge = {
      id: 'edge-1',
      source_node_id: '',
      target_node_id: '',
      edge_type: '',
      source: 'node-1',
      target: 'node-2',
      type: 'smoothstep',
      data: { edge_type: 'conditional' },
      condition_expression: null,
      source_port: '',
      target_port: '',
      max_iterations: 3,
      routing_label: 'retry',
    }

    expect(buildEdgePayload(edge)).toEqual({
      id: 'edge-1',
      source_node_id: 'node-1',
      target_node_id: 'node-2',
      edge_type: 'normal',
      condition_expression: null,
      hitl_review_config: null,
      source_port: 'out',
      target_port: 'in',
      max_iterations: 3,
      routing_label: 'retry',
    })
  })

  it('keeps explicit backend ids, ports, conditions and HITL config', () => {
    const edge: EditorEdge = {
      id: 'edge-2',
      source_node_id: 'node-1',
      target_node_id: 'node-2',
      edge_type: 'llm',
      condition_expression: 'state.ok',
      source_port: 'approved',
      target_port: 'input',
      hitl_review_config: HITL_CONFIG,
      source: 'vue-source',
      target: 'vue-target',
      type: 'smoothstep',
      data: { edge_type: 'llm' },
    }

    const payload = buildEdgePayload(edge)

    expect(payload).toEqual({
      id: 'edge-2',
      source_node_id: 'node-1',
      target_node_id: 'node-2',
      edge_type: 'llm',
      condition_expression: 'state.ok',
      hitl_review_config: HITL_CONFIG,
      source_port: 'approved',
      target_port: 'input',
    })
    expect(edge.source).toBe('vue-source')
    expect(edge.data).toEqual({ edge_type: 'llm' })
  })
})
