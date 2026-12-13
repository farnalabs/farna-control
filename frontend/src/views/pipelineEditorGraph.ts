// Backend graph records project onto the canvas cards and Vue Flow edges
// entirely through the shared projection adapter. Extracted from
// `PipelineEditorView.vue` (FAR-3175) to keep that view inside its complexity
// budget; the behaviour is unchanged.
import { projectCanvasEdge, projectGraphNode } from '../types/pipeline-graph-projection'
import type { CanvasFlowEdge, CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type {
  ConnectorBindingWire,
  EditableConnectorBinding,
  EditorEdge,
  EditorNode,
  PipelineGraphNodeWire,
} from './pipelineEditorTypes'

/** The model defaults the generated node contract requires and a raw node (a
 *  palette node, a recorded entry) may not carry; the projection reads only the
 *  fields set alongside them, so filling them cannot change its output. */
const WIRE_NODE_DEFAULTS = { idempotent: true, mode: 'llm', commands_concatenation_string: ' && ', read_only: false, single_pr_per_run: false, enable_heartbeat: true, join_partial_policy: 'collect_and_proceed', await_completion: false } as const satisfies Omit<PipelineGraphNodeWire, 'id' | 'node_type' | 'position'>

/** A raw binding as the wire binding; `trigger_run` is a draft's default action. */
function projectionBinding(binding: EditableConnectorBinding | null | undefined): ConnectorBindingWire | null {
  return binding ? { type: binding.type, instance_id: binding.instance_id, operation: binding.operation, dispatch_action: binding.dispatch_action ?? 'trigger_run', resource: binding.resource ?? null, filters: binding.filters, data: binding.data } : null
}

// Backend node types map onto their canvas card through the shared projection
// adapter (FAR-2475/FAR-2481) - the adapter delegates to the editor's node
// registry, where dispatch (FAR-1141) and connector (FAR-2089) are first-class
// card types that must never collapse into a generic agent node. Every canvas
// node originates here - both loadGraph() and loadViewedSnapshot() map through
// convertBackendNode.
export function convertBackendNode(n: EditorNode): CanvasNodeProjection {
  return projectGraphNode({ ...WIRE_NODE_DEFAULTS, id: n.id, node_type: n.node_type ?? 'agent', position: n.position ?? { x: 0, y: 0 }, label: n.label || undefined, description: n.description || undefined, hitl_config: n.hitl_config ?? null, policy_gate: n.policy_gate ?? null, parameter_set_id: n.parameter_set_id ?? null, parameter_overrides: n.parameter_overrides ?? null, capability_scope: n.capability_scope ?? null, connector_binding: projectionBinding(n.connector_binding), router_config: n.router_config ?? null })
}

// Backend edges map onto their Vue Flow edge entirely through the shared
// projection adapter (FAR-2482): projectCanvasEdge owns the variant stroke
// table and the `data` wrapper the canvas edge (PipelineEdge) consumes. Every canvas
// edge originates here - both loadGraph() and loadViewedSnapshot() map through
// convertBackendEdge.
export function convertBackendEdge(e: EditorEdge, i: number): CanvasFlowEdge {
  return projectCanvasEdge(e, i)
}
