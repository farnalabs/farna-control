import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import {
  CanonicalPipelineGraphEdgeSchema,
  CanonicalPipelineGraphNodeSchema,
  safeValidateCanonicalGraph,
  validateCanonicalGraph,
} from '../types/pipeline-graph'

const NODE_ID = '00000000-0000-0000-0000-000000000001'
const TARGET_ID = '00000000-0000-0000-0000-000000000002'
const EDGE_ID = '00000000-0000-0000-0000-000000000003'

const node = {
  id: NODE_ID,
  node_type: 'agent',
  position: { x: 0, y: 0 },
}

function nodeFieldEntriesSource(): string {
  const source = readFileSync(resolve(process.cwd(), 'src/types/pipeline-graph.ts'), 'utf8')
  const match = /const\s+NODE_FIELDS\s*=\s*new\s+Set\(\[([\s\S]*?)\]\)/.exec(source)
  if (match === null) throw new Error('NODE_FIELDS allowlist not found in pipeline-graph.ts')
  return (match[1] ?? '').replace(/\/\/[^\n]*/g, '')
}

const edge = {
  id: EDGE_ID,
  source_node_id: NODE_ID,
  target_node_id: TARGET_ID,
  edge_type: 'normal',
}

const routingEdges = [
  {
    ...edge,
    edge_type: 'loop',
    default_target: TARGET_ID,
    max_iterations: 3,
  },
  {
    ...edge,
    id: '00000000-0000-0000-0000-000000000004',
    edge_type: 'conditional',
    condition_expression: 'status == "ok"',
    routing_label: 'retry',
  },
]

describe('canonical pipeline graph schema', () => {
  it('accepts a canonical node and applies stable defaults', () => {
    const parsed = CanonicalPipelineGraphNodeSchema.parse(node)

    expect(parsed.id).toBe(NODE_ID)
    expect(parsed.idempotent).toBe(true)
    expect(parsed.join_partial_policy).toBe('collect_and_proceed')
  })

  it('accepts the seeded licence-gate node and its run-input config', () => {
    // FAR-2935: PipelineEditorView validates on save/arrange, so an installed
    // licence-gate pipeline must pass the same strict allowlist as the API.
    const parsed = validateCanonicalGraph({
      nodes: [
        {
          ...node,
          node_type: 'licence_gate',
          label: 'Licence and Dependency Gate',
          manifest_input_key: 'dependency_manifests',
          licence_inventory_input_key: 'licence_inventory',
        },
      ],
      edges: [],
    })

    expect(parsed.nodes[0].node_type).toBe('licence_gate')
    expect(parsed.nodes[0].manifest_input_key).toBe('dependency_manifests')
    expect(parsed.nodes[0].licence_inventory_input_key).toBe('licence_inventory')
  })

  it('accepts environment_profile_id on canonical nodes and preserves it', () => {
    const sandbox = CanonicalPipelineGraphNodeSchema.parse({
      ...node,
      node_type: 'sandbox_agent',
      environment_profile_id: 'prof-node',
    })
    expect(sandbox.environment_profile_id).toBe('prof-node')

    const composite = validateCanonicalGraph({
      nodes: [
        {
          ...node,
          id: TARGET_ID,
          node_type: 'composite',
          composite_ref: '00000000-0000-0000-0000-000000000005',
          environment_profile_id: 'prof-scope',
        },
      ],
      edges: [],
    })
    expect(composite.nodes[0].environment_profile_id).toBe('prof-scope')

    const cleared = CanonicalPipelineGraphNodeSchema.parse({
      ...node,
      node_type: 'sandbox_agent',
      environment_profile_id: null,
    })
    expect(cleared.environment_profile_id).toBeNull()
  })

  it('accepts and preserves environment_profile_id once in the canonical node field allowlist', () => {
    // FAR-3515: the strict node allowlist must accept the backend's
    // environment_profile_id field (string or null) and preserve it through
    // parsing, while declaring the field exactly once so the allowlist carries
    // no duplicate entry.
    const bound = CanonicalPipelineGraphNodeSchema.parse({
      ...node,
      node_type: 'sandbox_agent',
      environment_profile_id: 'prof-once',
    })
    expect(bound.environment_profile_id).toBe('prof-once')

    const cleared = CanonicalPipelineGraphNodeSchema.parse({
      ...node,
      node_type: 'sandbox_agent',
      environment_profile_id: null,
    })
    expect(cleared.environment_profile_id).toBeNull()

    const declarations = nodeFieldEntriesSource().match(/'environment_profile_id'/g) ?? []
    expect(declarations).toHaveLength(1)
  })

  it('accepts the agent version pin and environment profile binding serialized on every node', () => {
    // FAR-3521: PipelineGraphNode now serializes agent_version_id and
    // environment_profile_id on every node (null when unbound) via
    // model_dump(mode="json"). The strict schema rejects unknown keys, so
    // omitting either from NODE_FIELDS broke every editor save/arrange.
    const environmentProfileId = '00000000-0000-0000-0000-000000000005'
    const agentVersionId = '00000000-0000-0000-0000-000000000006'
    const parsed = validateCanonicalGraph({
      nodes: [
        {
          ...node,
          node_type: 'sandbox_agent',
          environment_profile_id: environmentProfileId,
          agent_version_id: agentVersionId,
        },
      ],
      edges: [],
    })

    expect(parsed.nodes[0].environment_profile_id).toBe(environmentProfileId)
    expect(parsed.nodes[0].agent_version_id).toBe(agentVersionId)

    // Backend output emits the keys as null on unbound nodes too.
    const unbound = validateCanonicalGraph({
      nodes: [{ ...node, environment_profile_id: null, agent_version_id: null }],
      edges: [],
    })
    expect(unbound.nodes[0].environment_profile_id).toBeNull()
    expect(unbound.nodes[0].agent_version_id).toBeNull()
  })

  it('accepts a canonical edge and applies port defaults', () => {
    const parsed = CanonicalPipelineGraphEdgeSchema.parse(edge)

    expect(parsed.source_port).toBe('out')
    expect(parsed.target_port).toBe('in')
  })

  it('accepts edge retry and on_failure_target fields on a canonical edge', () => {
    // The backend GET emits both keys on every edge (even null), and the
    // strict schema rejects unknown keys, so a missing entry broke every save.
    const retryEdge = { ...edge, retry: { max_attempts: 2, backoff: 1 } }
    const compensationEdge = { ...edge, id: '00000000-0000-0000-0000-000000000004', on_failure_target: TARGET_ID }
    const parsed = validateCanonicalGraph({ nodes: [node], edges: [retryEdge, compensationEdge] })

    expect(parsed.edges[0].retry).toEqual({ max_attempts: 2, backoff: 1 })
    expect(parsed.edges[1].on_failure_target).toBe(TARGET_ID)

    // The allowlist is still strict: an unknown edge key must throw.
    const unknownEdge = safeValidateCanonicalGraph({ nodes: [node], edges: [{ ...edge, rawEdge: true }] })
    expect(unknownEdge.success).toBe(false)
  })

  it('rejects unknown graph fields instead of silently dropping them', () => {
    const result = safeValidateCanonicalGraph({
      nodes: [{ ...node, rawNodes: [] }],
      edges: [edge],
    })

    expect(result.success).toBe(false)
  })

  it('accepts a node with a per-node environment_profile_id binding', () => {
    const parsed = validateCanonicalGraph({
      nodes: [
        { ...node, node_type: 'sandbox_agent', environment_profile_id: 'prof-e2b' },
        { ...node, id: TARGET_ID, node_type: 'manual', environment_profile_id: null },
      ],
      edges: [],
    })

    expect(parsed.nodes[0].environment_profile_id).toBe('prof-e2b')
    expect(parsed.nodes[1].environment_profile_id).toBeNull()
  })

  it('accepts loop and conditional routing edge fields', () => {
    const parsed = validateCanonicalGraph({
      nodes: [
        {
          ...node,
          routing_mode: 'llm',
          default_target: TARGET_ID,
          execution_metadata: { attempt: 2 },
          model_backend_id: 'backend-1',
          prompt_template: 'Hello {{ input.name }}',
          manual_prompt: 'Enter a value.',
          routing_prompt: 'Choose a route.',
        },
      ],
      edges: routingEdges,
    })

    expect(parsed.edges[0].max_iterations).toBe(3)
    expect(parsed.edges[1].routing_label).toBe('retry')
    expect(parsed.edges[1].edge_type).toBe('conditional')
  })

  it("rejects 'llm' as an edge_type because it is a node routing_mode, not an edge kind", () => {
    // The backend PipelineGraphEdge write model constrains edge_type to
    // normal|reject|conditional|loop; an 'llm' edge is a 422. The compiler
    // derives LLM branching from the source node's routing_mode.
    const result = safeValidateCanonicalGraph({
      nodes: [node],
      edges: [{ ...edge, edge_type: 'llm' }],
    })

    expect(result.success).toBe(false)
    if (!result.success) {
      expect(result.error.message).toContain('invalid edge_type')
    }
  })

  it('validates complete graph payloads for save requests', () => {
    const parsed = validateCanonicalGraph({ nodes: [node], edges: [edge] })

    expect(parsed.nodes).toHaveLength(1)
    expect(parsed.edges).toHaveLength(1)
  })

  it('accepts the seeded licence_gate node and its run-input key overrides', () => {
    // The installed licence-gate pipeline seeds this exact node shape (FAR-2935).
    // validateCanonicalGraph runs on arrange/save, so a missing node_type or
    // field entry makes the installed gate unsaveable.
    const licenceGateNode = {
      id: NODE_ID,
      node_type: 'licence_gate',
      label: 'Licence gate',
      position: { x: 50, y: 100 },
      manifest_input_key: 'dependency_manifests',
      licence_inventory_input_key: 'licence_inventory',
    }

    const parsed = validateCanonicalGraph({ nodes: [licenceGateNode], edges: [] })

    expect(parsed.nodes[0].node_type).toBe('licence_gate')
    expect(parsed.nodes[0].manifest_input_key).toBe('dependency_manifests')
    expect(parsed.nodes[0].licence_inventory_input_key).toBe('licence_inventory')
  })

  it('labels a node with a non-string id by its index instead of stringifying it', () => {
    const result = safeValidateCanonicalGraph({
      nodes: [{ id: 42, position: { x: 0, y: 0 }, rawNodes: [] }],
      edges: [],
    })

    expect(result.success).toBe(false)
    if (!result.success) {
      expect(result.error.message).toContain('Node #0 contains unknown fields')
    }
  })

  it('labels an edge with a non-string id by its index instead of "[object Object]"', () => {
    const result = safeValidateCanonicalGraph({
      nodes: [],
      edges: [{ id: { nested: true }, source_node_id: NODE_ID, target_node_id: TARGET_ID, edge_type: 'normal', rawEdges: [] }],
    })

    expect(result.success).toBe(false)
    if (!result.success) {
      expect(result.error.message).toContain('Edge #0 contains unknown fields')
    }
  })
})
