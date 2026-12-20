import { describe, it, expect } from 'vitest'
import {
  HISTORIC_SECRET_FIELDS,
  historicItems,
  readHistoricGraph,
  stripHistoricList,
  stripHistoricSecrets,
} from '../views/pipelineEditorHistoric'
import { convertBackendEdge, convertBackendNode } from '../views/pipelineEditorGraph'

describe('pipelineEditorHistoric', () => {
  it('lists the credential-bearing fields stripped from a historic graph', () => {
    expect([...HISTORIC_SECRET_FIELDS]).toEqual([
      'env_vars',
      'context_files',
      'composite_parameter_values',
      'parameter_overrides',
    ])
  })

  it('strips top-level and data-wrapped credential fields without mutating the input', () => {
    const input: Record<string, unknown> = {
      id: 'node-1',
      label: 'Keep me',
      env_vars: { TOKEN: 'secret' },
      context_files: { 'a.txt': 'secret' },
      composite_parameter_values: { p: 'v' },
      parameter_overrides: { k: 'v' },
      data: {
        keep: true,
        env_vars: { TOKEN: 'secret' },
        context_files: { 'a.txt': 'secret' },
        composite_parameter_values: { p: 'v' },
        parameter_overrides: { k: 'v' },
      },
    }
    const result = stripHistoricSecrets(input)
    expect(result).toEqual({
      id: 'node-1',
      label: 'Keep me',
      data: { keep: true },
    })
    expect(input.env_vars).toEqual({ TOKEN: 'secret' })
  })

  it('leaves a value without a data record otherwise intact', () => {
    const input: Record<string, unknown> = {
      id: 'node-2',
      env_vars: { TOKEN: 'secret' },
      data: 'not-a-record',
    }
    expect(stripHistoricSecrets(input)).toEqual({
      id: 'node-2',
      data: 'not-a-record',
    })
  })

  it('returns a null or non-object value untouched', () => {
    const strip = (value: unknown): unknown => Reflect.apply(stripHistoricSecrets, undefined, [value])
    expect(strip(null)).toBeNull()
    expect(strip(42)).toBe(42)
    expect(strip('text')).toBe('text')
  })

  it('returns recorded graph entries as an array and a non-array as empty', () => {
    expect(historicItems(['a', 'b'])).toEqual(['a', 'b'])
    expect(historicItems(null)).toEqual([])
    expect(historicItems({ nodes: [] })).toEqual([])
  })

  it('reads a frozen graph payload and returns null without a graph object', () => {
    expect(readHistoricGraph(null)).toBeNull()
    expect(readHistoricGraph('graph')).toBeNull()
    expect(readHistoricGraph(42)).toBeNull()
    expect(readHistoricGraph({})).toEqual({ nodes: [], edges: [] })
    expect(readHistoricGraph({ nodes: 'bad', edges: 7 })).toEqual({ nodes: [], edges: [] })
    const nodes = [{ id: 'n1' }]
    const edges = [{ id: 'e1' }]
    expect(readHistoricGraph({ nodes, edges })).toEqual({ nodes, edges })
  })

  it('strips credential fields from every node in a projected list', () => {
    const node = convertBackendNode({
      id: 'n1',
      node_type: 'agent',
      label: 'Agent',
      position: { x: 0, y: 0 },
      parameter_overrides: { threshold: 1 },
    })
    Reflect.set(node, 'env_vars', { TOKEN: 'secret' })
    const [stripped] = stripHistoricList([node])
    expect(Reflect.get(stripped, 'env_vars')).toBeUndefined()
    expect(stripped.id).toBe('n1')
    expect(stripped.data.parameter_overrides).toBeUndefined()
    expect(node.data.parameter_overrides).toEqual({ threshold: 1 })
    expect(Reflect.get(node, 'env_vars')).toEqual({ TOKEN: 'secret' })
  })

  it('strips credential fields from every edge in a projected list', () => {
    const edge = convertBackendEdge(
      {
        id: 'e1',
        source_node_id: 'n1',
        target_node_id: 'n2',
        edge_type: 'normal',
        source_port: 'out',
        target_port: 'in',
      },
      0,
    )
    Reflect.set(edge, 'env_vars', { TOKEN: 'secret' })
    Reflect.set(edge.data, 'context_files', { 'a.txt': 'secret' })
    const [stripped] = stripHistoricList([edge])
    expect(Reflect.get(stripped, 'env_vars')).toBeUndefined()
    expect(Reflect.get(stripped.data, 'context_files')).toBeUndefined()
    expect(stripped.id).toBe('e1')
    expect(Reflect.get(edge, 'env_vars')).toEqual({ TOKEN: 'secret' })
    expect(Reflect.get(edge.data, 'context_files')).toEqual({ 'a.txt': 'secret' })
  })
})
