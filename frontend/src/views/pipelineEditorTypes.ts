// Generated OpenAPI types, plus the editor-local shapes derived from them.
// Extracted from `PipelineEditorView.vue` (FAR-3175) to keep that view inside
// its complexity budget.
import type { components } from '../lib/api/schema'
import type { CapabilityScopeLike } from '../utils/pipeline-graph'
import type { PipelineGraphEdgeInput } from '../types/pipeline-graph-projection'

export type PipelineGraphNodeWire = components['schemas']['PipelineGraphNode']
export type ConnectorBindingWire = components['schemas']['ConnectorBinding']
export type HitlReviewConfigWire = components['schemas']['HitlReviewConfig']
export type PipelineRecord = components['schemas']['PipelineResponse'] & { trigger_type?: string | null }
export type ConnectorRecord = components['schemas']['ConnectorResponse']
export type ModelBackendRecord = components['schemas']['ModelBackendResponse']
export type SchemaRecord = components['schemas']['farna__api__routes__schemas__SchemaResponse']
export type ParameterSchemaRecord = components['schemas']['farna__api__routes__parameter_schemas__SchemaResponse']
export type ParameterSetRecord = components['schemas']['SetResponse']
export type SnapshotRecord = components['schemas']['SnapshotResponse']
export type AgentRecord = components['schemas']['AgentResponse'] & { parameter_schema_id?: string | null }
export type ParameterDefinition = components['schemas']['ParameterDef']
export interface EditableConnectorBinding { type: string; instance_id: string; operation: ConnectorBindingWire['operation']; dispatch_action?: ConnectorBindingWire['dispatch_action']; resource?: string | null; filters?: Record<string, unknown>; data?: Record<string, unknown> }
export type EditorNode = Omit<Partial<PipelineGraphNodeWire>, 'id' | 'connector_binding' | 'capability_scope'> & { id: string; connector_binding?: EditableConnectorBinding | null; capability_scope?: CapabilityScopeLike | null; width?: number; height?: number }
export type EditorEdge = PipelineGraphEdgeInput & { source?: string; target?: string; type?: string; data?: unknown }
export interface CanvasNodeClickEvent { node?: { id: string } | null }
export interface CanvasEdgeClickEvent { edge?: { id: string } | null }
export function isPlainRecord(value: unknown): value is Record<string, unknown> { return typeof value === 'object' && value !== null && !Array.isArray(value) }
