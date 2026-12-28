import {
  isPlainRecord,
  type AgentRecord,
  type ConnectorRecord,
  type EditorEdge,
  type EditorNode,
  type HitlReviewConfigWire,
  type ParameterSchemaRecord,
  type ParameterSetRecord,
  type PipelineRecord,
} from '../../views/pipelineEditorTypes'
import type {
  CanvasEdgeData,
  CanvasFlowEdge,
  CanvasNodeData,
  CanvasNodeProjection,
} from '../../types/pipeline-graph-projection'

export type HitlConfigFixture = Omit<Partial<HitlReviewConfigWire>, 'check_condition'> & {
  check_condition?: Partial<NonNullable<HitlReviewConfigWire['check_condition']>> | null
  [extra: string]: unknown
}

export interface RawNodeFixture
  extends Omit<
    EditorNode,
    'node_type' | 'hitl_config' | 'agent_commands' | 'commands_concatenation_string'
  > {
  node_type?: string
  hitl_config?: HitlConfigFixture | null
  agent_command?: string | null
  agent_commands?: unknown[] | null
  commands_concatenation_string?: string | null
  execution_metadata?: Record<string, unknown>
  [extra: string]: unknown
}

export interface RawEdgeFixture
  extends Omit<
    EditorEdge,
    | 'id'
    | 'source_node_id'
    | 'target_node_id'
    | 'edge_type'
    | 'hitl_review_config'
    | 'source_port'
    | 'target_port'
  > {
  id: string
  source_node_id?: string
  target_node_id?: string
  edge_type?: string
  source_port?: string
  target_port?: string
  hitl_review_config?: HitlConfigFixture | null
  default_target?: string | null
  [extra: string]: unknown
}

export interface FlowNodeFixture extends Partial<Omit<CanvasNodeProjection, 'id' | 'data'>> {
  id: string
  data: Partial<CanvasNodeData>
}

export interface FlowEdgeFixture extends Partial<Omit<CanvasFlowEdge, 'id' | 'data'>> {
  id: string
  data: Partial<Omit<CanvasEdgeData, 'hitl_review_config'>> & {
    hitl_review_config?: HitlConfigFixture | null
  }
}

export type AgentFixture = Partial<AgentRecord>
export type ConnectorFixture = Partial<ConnectorRecord>
export type ParameterSchemaFixture = Partial<ParameterSchemaRecord>
export type ParameterSetFixture = Partial<ParameterSetRecord>

export type PipelineFixture = Omit<Partial<PipelineRecord>, 'retry_policy'> & {
  retry_policy?: Record<string, unknown> | unknown[] | null
}

export function makeEditorVmGuard<T>(required: {
  keys?: readonly string[]
  functions?: readonly string[]
}): (value: unknown) => value is T {
  return (value: unknown): value is T => {
    if (!isPlainRecord(value)) return false
    const keysPresent = (required.keys ?? []).every((key) => key in value)
    const functionsPresent = (required.functions ?? []).every(
      (name) => typeof Reflect.get(value, name) === 'function',
    )
    return keysPresent && functionsPresent
  }
}

export function requireEditorVm<T>(
  wrapper: { vm: unknown },
  isVm: (value: unknown) => value is T,
): T {
  if (!isVm(wrapper.vm)) {
    throw new Error('mounted instance does not expose the PipelineEditorView bindings')
  }
  return wrapper.vm
}
