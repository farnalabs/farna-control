import { describe, it, expect } from 'vitest'

import {
  edgeGateOwnedByHitlNode,
  hitlEdgeIssue,
  hitlNodeIds,
  hitlNodeIssue,
  isHitlNode,
} from '../../composables/legacyHitlIssues'

/**
 * The legacy HITL scan reads raw graph rows the editor holds loosely: ids may
 * arrive as any JSON value. These tests pin the coercion boundary so an id is
 * only ever stringified when it is a string or a number, and a structured
 * value can never leak Object's default `[object Object]` stringification into
 * a list key (SonarCloud typescript:S6551).
 */
describe('legacyHitlIssues id coercion', () => {
  it('keys a HITL edge by its id when the id is a primitive', () => {
    const edge = {
      id: 'edge-1',
      source_node_id: 'a',
      target_node_id: 'b',
      hitl_review_config: { description: 'too short' },
    }

    expect(hitlEdgeIssue(edge, new Set())?.key).toBe('edge:edge-1')
  })

  it('edge key falls back to source-to-target when the edge id is not a primitive', () => {
    const edge = {
      id: { nested: true },
      source_node_id: 'a',
      target_node_id: 'b',
      hitl_review_config: { description: 'too short' },
    }

    const key = hitlEdgeIssue(edge, new Set())?.key

    expect(key).toBe('edge:#a->#b')
    expect(key).not.toContain('[object Object]')
  })

  it('coerces a numeric node id to a string without object stringification', () => {
    expect(hitlNodeIssue({ id: 42 }).key).toBe('node:42')
  })

  it('does not treat an untyped edge id as owned by a HITL node', () => {
    expect(edgeGateOwnedByHitlNode({ source_node_id: { nested: true } }, new Set(['a']))).toBe(false)
  })

  it('a HITL-typed record with no id is not a HITL node (the !node.id arm)', () => {
    const noId = { node_type: 'hitl', label: 'no id' }

    expect(isHitlNode(noId)).toBe(false)
    expect(hitlNodeIds([noId]).size).toBe(0)
  })
})
