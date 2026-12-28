import type { AgentRecord, ConnectorRecord, EditableConnectorBinding, EditorNode } from './pipelineEditorTypes'

export function connectorName(
  binding: { type: string; instance_id: string } | null | undefined,
  connectors: ConnectorRecord[],
  shortId: (id: string) => string,
): string {
  if (!binding) return '-'
  const conn = connectors.find((c) => c.id === binding.instance_id)
  if (conn) return `${conn.name} (${binding.type})`
  return binding.instance_id ? `${binding.type} / ${shortId(binding.instance_id)}` : binding.type
}

export function connectorNodeFieldTexts(
  node: { connector_binding?: EditableConnectorBinding | null } | null,
): { filters: string; data: string } {
  const binding = node?.connector_binding
  return {
    filters: JSON.stringify(binding?.filters ?? {}, null, 2),
    data: JSON.stringify(binding?.data ?? {}, null, 2),
  }
}

export function ensureConnectorNodeBinding(node: EditorNode | null): EditableConnectorBinding | null {
  if (!node) return null
  if (!node.connector_binding || typeof node.connector_binding !== 'object') {
    node.connector_binding = { type: '', instance_id: '', operation: 'query' }
  }
  return node.connector_binding
}

export function parseConnectorNodeJson(
  text: string,
  isPlainRecord: (value: unknown) => value is Record<string, unknown>,
): { ok: true; value: Record<string, unknown> } | { ok: false; reason: 'invalid' | 'not_object' } {
  let parsed: unknown
  try {
    parsed = text.trim() === '' ? {} : JSON.parse(text)
  } catch {
    return { ok: false, reason: 'invalid' }
  }
  if (!isPlainRecord(parsed)) return { ok: false, reason: 'not_object' }
  return { ok: true, value: parsed }
}

export function nodeAgent(node: EditorNode | null, agents: AgentRecord[]): AgentRecord | undefined {
  return agents.find((agent) => agent.id === node?.agent_id)
}

export function agentConnectorTypes(agent: AgentRecord | undefined): Set<unknown> {
  return new Set((agent?.connector_type_refs ?? []).map((ref) => ref.connector_type))
}

export function buildCapabilityScope(
  allowedConnectors: string[],
  allowedTools: string[],
  contextScope: string[],
): { allowed_connectors?: string[]; allowed_tools?: string[]; context_scope?: string[] } | null {
  const hasAny = allowedConnectors.length > 0 || allowedTools.length > 0 || contextScope.length > 0
  if (!hasAny) return null
  return {
    ...(allowedConnectors.length > 0 ? { allowed_connectors: [...allowedConnectors] } : {}),
    ...(allowedTools.length > 0 ? { allowed_tools: [...allowedTools] } : {}),
    ...(contextScope.length > 0 ? { context_scope: [...contextScope] } : {}),
  }
}

export function appendCapabilityEntry(values: string[], rawInput: string): boolean {
  const entry = rawInput.trim()
  if (!entry) return false
  if (!values.includes(entry)) values.push(entry)
  return true
}

export function removeCapabilityEntry(values: string[], value: string): void {
  const index = values.indexOf(value)
  if (index >= 0) values.splice(index, 1)
}

export function unboundAgentNodeLabels(nodes: EditorNode[]): string[] {
  return nodes.filter((node) => node.node_type === 'agent' && !node.agent_id).map((node) => node.label || node.id)
}
