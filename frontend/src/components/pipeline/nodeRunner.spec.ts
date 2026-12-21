import { describe, it, expect } from 'vitest'
import {
  isNodeRunnerServerMessage,
  normalizeRunnerProfileId,
  parseRunnerPinEntry,
  resolveCompositeRunnerScope,
  resolveSandboxNodeRunner,
  selectNodeRunnerServerError,
} from './nodeRunner'

describe('nodeRunner resolution helpers', () => {
  it('normalizes profile ids and treats blank values as unbound', () => {
    expect(normalizeRunnerProfileId('  prof-a  ')).toBe('prof-a')
    expect(normalizeRunnerProfileId('')).toBeNull()
    expect(normalizeRunnerProfileId('   ')).toBeNull()
    expect(normalizeRunnerProfileId(null)).toBeNull()
    expect(normalizeRunnerProfileId({ id: 'prof-a' })).toBeNull()
  })

  it('resolves sandbox precedence: node override, nearest composite scope, pipeline default, legacy route', () => {
    expect(
      resolveSandboxNodeRunner({
        environmentProfileId: ' prof-node ',
        enclosingComposites: [
          { nodeId: 'comp-near', environmentProfileId: 'prof-comp-near' },
          { nodeId: 'comp-far', environmentProfileId: 'prof-comp-far' },
        ],
        pipelineDefaultProfileId: 'prof-default',
      }),
    ).toEqual({ profileId: 'prof-node', source: 'node', scopeNodeId: null })

    expect(
      resolveSandboxNodeRunner({
        environmentProfileId: '',
        enclosingComposites: [
          { nodeId: 'comp-near', environmentProfileId: '' },
          { nodeId: 'comp-far', environmentProfileId: 'prof-comp-far' },
        ],
        pipelineDefaultProfileId: 'prof-default',
      }),
    ).toEqual({ profileId: 'prof-comp-far', source: 'composite', scopeNodeId: 'comp-far' })

    expect(
      resolveSandboxNodeRunner({
        environmentProfileId: null,
        enclosingComposites: [],
        pipelineDefaultProfileId: 'prof-default',
      }),
    ).toEqual({ profileId: 'prof-default', source: 'pipeline_default', scopeNodeId: null })

    expect(
      resolveSandboxNodeRunner({
        environmentProfileId: null,
        pipelineDefaultProfileId: '   ',
      }),
    ).toEqual({ profileId: null, source: 'legacy_default', scopeNodeId: null })
  })

  it('resolves a composite scope from its own binding or inherited pipeline default', () => {
    expect(
      resolveCompositeRunnerScope({ environmentProfileId: 'prof-scope', pipelineDefaultProfileId: 'prof-default' }),
    ).toEqual({ profileId: 'prof-scope', source: 'composite', scopeNodeId: null })
    expect(
      resolveCompositeRunnerScope({ environmentProfileId: null, pipelineDefaultProfileId: 'prof-default' }),
    ).toEqual({ profileId: 'prof-default', source: 'pipeline_default', scopeNodeId: null })
    expect(resolveCompositeRunnerScope({ environmentProfileId: null, pipelineDefaultProfileId: null })).toEqual({
      profileId: null,
      source: 'legacy_default',
      scopeNodeId: null,
    })
  })

  it('reads a frozen snapshot pin entry with its scope source', () => {
    const pins = {
      leaves: {
        leafNode: { effective_profile_id: 'prof-node', scope_source: 'node' },
        compositeLeaf: { effective_profile_id: 'prof-comp', scope_source: 'composite:scope-node' },
        defaultLeaf: { effective_profile_id: 'prof-default', scope_source: 'pipeline_default' },
        unboundLeaf: { effective_profile_id: null, scope_source: null },
      },
    }
    expect(parseRunnerPinEntry(pins, 'leafNode')).toEqual({
      profileId: 'prof-node',
      source: 'node',
      scopeNodeId: null,
    })
    expect(parseRunnerPinEntry(pins, 'compositeLeaf')).toEqual({
      profileId: 'prof-comp',
      source: 'composite',
      scopeNodeId: 'scope-node',
    })
    expect(parseRunnerPinEntry(pins, 'defaultLeaf')).toEqual({
      profileId: 'prof-default',
      source: 'pipeline_default',
      scopeNodeId: null,
    })
    expect(parseRunnerPinEntry(pins, 'unboundLeaf')).toEqual({
      profileId: null,
      source: 'legacy_default',
      scopeNodeId: null,
    })
    expect(parseRunnerPinEntry(pins, 'missing')).toBeNull()
    expect(parseRunnerPinEntry(null, 'leafNode')).toBeNull()
    expect(parseRunnerPinEntry({ leaves: 'bad' }, 'leafNode')).toBeNull()
    expect(parseRunnerPinEntry({ leaves: { leafNode: 'bad' } }, 'leafNode')).toBeNull()
    expect(parseRunnerPinEntry({ leaves: { leafNode: { scope_source: 'node' } } }, 'leafNode')).toBeNull()
    expect(
      parseRunnerPinEntry({ leaves: { leafNode: { effective_profile_id: 42 } } }, 'leafNode'),
    ).toBeNull()
    expect(
      parseRunnerPinEntry(
        { leaves: { leafNode: { effective_profile_id: 'prof-a', scope_source: 'composite:' } } },
        'leafNode',
      ),
    ).toEqual({ profileId: 'prof-a', source: 'composite', scopeNodeId: null })
  })

  it('classifies server runner messages by node id or environment-profile markers when a profile is bound', () => {
    expect(isNodeRunnerServerMessage("node 'node-1' requires an agent", 'node-1', null)).toBe(true)
    expect(
      isNodeRunnerServerMessage(
        "Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'X'",
        'node-1',
        'prof-x',
      ),
    ).toBe(true)
    expect(isNodeRunnerServerMessage('node_environment_profile_binding_disabled: flag required', 'node-1', 'prof-x')).toBe(
      true,
    )
    expect(isNodeRunnerServerMessage('node_environment_profile_binding_disabled: flag required', 'node-1', null)).toBe(
      false,
    )
    expect(isNodeRunnerServerMessage('Hitl description too short', 'node-1', 'prof-x')).toBe(false)
    expect(isNodeRunnerServerMessage('', 'node-1', 'prof-x')).toBe(false)
    expect(isNodeRunnerServerMessage(null, 'node-1', 'prof-x')).toBe(false)
  })

  it('selects node-specific validation issues first, then server save/run errors', () => {
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveProfileId: 'prof-a',
        saveError: "node 'node-1' environment_profile_team_mismatch",
        validationIssues: [
          { node_id: 'node-1', message: 'NODE_ENV_PROFILE_INVALID: node profile missing' },
          { node_id: 'node-2', message: 'other node error' },
          { node_id: null, message: 'Agent X requires capabilities not declared by EnvironmentProfile Y' },
          { node_id: null, message: 'unrelated message' },
          { node_id: 'node-1', message: '   ' },
        ],
      }),
    ).toBe(
      'NODE_ENV_PROFILE_INVALID: node profile missing Agent X requires capabilities not declared by EnvironmentProfile Y',
    )
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveProfileId: 'prof-a',
        saveError: "node 'node-1' environment_profile_team_mismatch",
        validationIssues: [{ node_id: 'node-2', message: 'other' }],
      }),
    ).toBe("node 'node-1' environment_profile_team_mismatch")
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveProfileId: 'prof-a',
        runError: 'Agent X requires capabilities not declared by EnvironmentProfile Y',
      }),
    ).toBe('Agent X requires capabilities not declared by EnvironmentProfile Y')
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveProfileId: 'prof-a',
        saveError: 'unrelated save failure',
        runError: 'unrelated run failure',
      }),
    ).toBeNull()
  })
})
