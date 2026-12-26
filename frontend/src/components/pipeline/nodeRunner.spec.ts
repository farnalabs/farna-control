import { describe, it, expect } from 'vitest'
import {
  isNodeRunnerErrorCode,
  isNodeRunnerServerMessage,
  isRunnerValidationIssue,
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
        enclosingComposites: [{ environmentProfileId: 'prof-comp-no-node' }],
        pipelineDefaultProfileId: 'prof-default',
      }),
    ).toEqual({ profileId: 'prof-comp-no-node', source: 'composite', scopeNodeId: null })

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

  it('resolves a composite scope from its own binding, enclosing composite scope, or pipeline default', () => {
    expect(
      resolveCompositeRunnerScope({ environmentProfileId: 'prof-scope', pipelineDefaultProfileId: 'prof-default' }),
    ).toEqual({ profileId: 'prof-scope', source: 'composite', scopeNodeId: null })

    expect(
      resolveCompositeRunnerScope({
        environmentProfileId: null,
        enclosingComposites: [
          { nodeId: 'outer-near', environmentProfileId: '' },
          { nodeId: 'outer', environmentProfileId: 'prof-outer' },
        ],
        pipelineDefaultProfileId: 'prof-default',
      }),
    ).toEqual({ profileId: 'prof-outer', source: 'composite', scopeNodeId: 'outer' })

    expect(
      resolveCompositeRunnerScope({
        environmentProfileId: null,
        enclosingComposites: [{ environmentProfileId: 'prof-outer-no-node' }],
        pipelineDefaultProfileId: 'prof-default',
      }),
    ).toEqual({ profileId: 'prof-outer-no-node', source: 'composite', scopeNodeId: null })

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
    expect(
      parseRunnerPinEntry(
        { leaves: { leafNode: { effective_profile_id: 'prof-a', scope_source: null } } },
        'leafNode',
      ),
    ).toEqual({ profileId: 'prof-a', source: 'node', scopeNodeId: null })
  })

  it('classifies only runner-specific server codes and markers, not bare node ids', () => {
    expect(isNodeRunnerServerMessage("node 'node-1' requires an agent")).toBe(false)
    expect(isNodeRunnerServerMessage("SANDBOX_MISSING_COMMAND: node 'node-1' has no command")).toBe(false)
    expect(isNodeRunnerServerMessage("HITL_REVIEW_DESCRIPTION_REQUIRED: node 'node-1' gate is too short")).toBe(false)
    expect(isNodeRunnerServerMessage("node 'node-1' contains unknown fields: rawField")).toBe(false)
    expect(isNodeRunnerServerMessage('node_environment_profile_invalid: node profile missing')).toBe(true)
    expect(isNodeRunnerServerMessage('pipeline_environment_profile_invalid: pipeline default missing')).toBe(true)
    expect(isNodeRunnerServerMessage('node_environment_profile_binding_disabled: flag required')).toBe(true)
    expect(isNodeRunnerServerMessage('environment_profile_pin_mismatch: digest changed')).toBe(true)
    expect(isNodeRunnerServerMessage('environment_profile_team_mismatch: team private')).toBe(true)
    expect(isNodeRunnerServerMessage('ENV_PROFILE_NOT_FOUND: EnvironmentProfile missing')).toBe(true)
    expect(isNodeRunnerServerMessage('ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING: too slow')).toBe(true)
    expect(isNodeRunnerServerMessage('ENV_MISSING_CAPABILITIES: missing docker')).toBe(true)
    expect(isNodeRunnerServerMessage('ENVIRONMENT_PROFILE_TEAM_MISMATCH: team private')).toBe(true)
    expect(isNodeRunnerServerMessage('SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP: timeout too large')).toBe(true)
    expect(isNodeRunnerServerMessage("Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'X'")).toBe(
      true,
    )
    expect(isNodeRunnerServerMessage('EnvironmentProfile 123 not found')).toBe(true)
    expect(isNodeRunnerServerMessage('Environment profile is team-private')).toBe(true)
    expect(isNodeRunnerServerMessage('')).toBe(false)
    expect(isNodeRunnerServerMessage('   ')).toBe(false)
    expect(isNodeRunnerServerMessage(null)).toBe(false)
  })

  it('classifies validation codes with the runner allowlist only', () => {
    expect(isNodeRunnerErrorCode('NODE_ENV_PROFILE_INVALID')).toBe(true)
    expect(isNodeRunnerErrorCode('PIPELINE_ENV_PROFILE_INVALID')).toBe(true)
    expect(isNodeRunnerErrorCode('NODE_ENVIRONMENT_PROFILE_BINDING_DISABLED')).toBe(true)
    expect(isNodeRunnerErrorCode('environment_profile_team_mismatch')).toBe(true)
    expect(isNodeRunnerErrorCode('ENV_PROFILE_NOT_FOUND')).toBe(true)
    expect(isNodeRunnerErrorCode('ENV_MISSING_CAPABILITIES')).toBe(true)
    expect(isNodeRunnerErrorCode('SANDBOX_TIMEOUT_EXCEEDS_PROFILE_CAP')).toBe(true)
    expect(isNodeRunnerErrorCode('SANDBOX_MISSING_COMMAND')).toBe(false)
    expect(isNodeRunnerErrorCode('HITL_REVIEW_DESCRIPTION_REQUIRED')).toBe(false)
    expect(isNodeRunnerErrorCode('')).toBe(false)
    expect(isNodeRunnerErrorCode(null)).toBe(false)

    expect(
      isRunnerValidationIssue(
        { node_id: 'node-1', code: 'NODE_ENV_PROFILE_INVALID', message: 'node profile missing' },
        'node-1',
      ),
    ).toBe(true)
    expect(
      isRunnerValidationIssue(
        { node_id: 'node-1', code: 'SANDBOX_MISSING_COMMAND', message: 'node profile missing' },
        'node-1',
      ),
    ).toBe(false)
    expect(
      isRunnerValidationIssue(
        { node_id: 'node-2', code: 'NODE_ENV_PROFILE_INVALID', message: 'other node' },
        'node-1',
      ),
    ).toBe(false)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'ENV_MISSING_CAPABILITIES', message: 'capabilities missing' },
        'node-1',
        { effectiveSource: 'pipeline_default', effectiveProfileId: 'prof-default' },
      ),
    ).toBe(true)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'ENV_PROFILE_NOT_FOUND', message: 'EnvironmentProfile prof-default not found' },
        'node-1',
        { effectiveSource: 'legacy_default' },
      ),
    ).toBe(true)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'SANDBOX_MISSING_COMMAND', message: 'not a runner issue' },
        'node-1',
        { effectiveSource: 'pipeline_default' },
      ),
    ).toBe(false)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'ENV_MISSING_CAPABILITIES', message: "Agent A requires capabilities not declared by EnvironmentProfile 'Cloud Sandbox'" },
        'node-1',
        { effectiveSource: 'node', effectiveProfileId: 'prof-e2b', effectiveProfileName: 'Cloud Sandbox' },
      ),
    ).toBe(true)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'ENV_MISSING_CAPABILITIES', message: "Agent A requires capabilities not declared by EnvironmentProfile 'Cloud Sandbox'" },
        'node-1',
        { effectiveSource: 'node', effectiveProfileId: 'prof-docker', effectiveProfileName: 'Staging Docker' },
      ),
    ).toBe(false)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'ENV_PROFILE_NOT_FOUND', message: 'EnvironmentProfile prof-e2b not found' },
        'node-1',
        { effectiveSource: 'composite', effectiveProfileId: 'prof-e2b' },
      ),
    ).toBe(true)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: null, message: 'EnvironmentProfile missing' },
        'node-1',
      ),
    ).toBe(false)
    expect(
      isRunnerValidationIssue(
        { node_id: null, code: 'ENV_MISSING_CAPABILITIES', message: null },
        'node-1',
        { effectiveSource: 'node', effectiveProfileId: 'prof-e2b' },
      ),
    ).toBe(false)
    expect(isRunnerValidationIssue(null, 'node-1')).toBe(false)
  })

  it('selects runner validation issues for the node and inherited pipeline-default issues', () => {
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveSource: 'pipeline_default',
        saveError: "node 'node-1' environment_profile_team_mismatch",
        validationIssues: [
          { node_id: 'node-1', code: 'NODE_ENV_PROFILE_INVALID', message: 'NODE_ENV_PROFILE_INVALID: node profile missing' },
          { node_id: 'node-1', code: 'ENV_MISSING_CAPABILITIES', message: 'capabilities missing' },
          { node_id: null, code: 'ENV_MISSING_CAPABILITIES', message: 'pipeline default capabilities missing' },
          { node_id: 'node-2', code: 'NODE_ENV_PROFILE_INVALID', message: 'other node error' },
          { node_id: 'node-1', code: 'SANDBOX_MISSING_COMMAND', message: 'non-runner issue for this node' },
          { node_id: null, code: 'SANDBOX_MISSING_COMMAND', message: 'non-runner null-node issue' },
          { node_id: 'node-1', code: 'NODE_ENV_PROFILE_INVALID', message: '   ' },
        ],
      }),
    ).toBe(
      'NODE_ENV_PROFILE_INVALID: node profile missing capabilities missing pipeline default capabilities missing',
    )
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveSource: 'pipeline_default',
        validationIssues: [
          { node_id: null, code: 'SANDBOX_MISSING_COMMAND', message: 'non-runner null-node issue' },
          { node_id: null, code: 'ENV_PROFILE_NOT_FOUND', message: 'pipeline default profile missing' },
        ],
      }),
    ).toBe('pipeline default profile missing')
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        effectiveSource: 'node',
        effectiveProfileId: 'prof-docker',
        effectiveProfileName: 'Staging Docker',
        validationIssues: [
          { node_id: null, code: 'ENV_PROFILE_NOT_FOUND', message: 'EnvironmentProfile prof-e2b not found' },
          { node_id: null, code: 'ENV_MISSING_CAPABILITIES', message: "Agent A requires capabilities not declared by EnvironmentProfile 'Staging Docker'" },
        ],
      }),
    ).toBe("Agent A requires capabilities not declared by EnvironmentProfile 'Staging Docker'")
  })

  it('scopes runner save/run errors to the named node', () => {
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        saveError: "node_environment_profile_invalid: node 'node-2' environment_profile_id 'x' does not resolve",
      }),
    ).toBeNull()
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        runError: "node_environment_profile_invalid: node 'node-2' declares an invalid environment_profile_id",
      }),
    ).toBeNull()
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        saveError: "node_environment_profile_invalid: node 'node-1' environment_profile_id 'x' does not resolve",
      }),
    ).toBe("node_environment_profile_invalid: node 'node-1' environment_profile_id 'x' does not resolve")
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        runError: "composite node 'scope-1' environment profile 'p' does not resolve (required by sandbox node 'node-1')",
      }),
    ).toContain("sandbox node 'node-1'")
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        runError: "composite node 'scope-1' environment profile 'p' does not resolve (required by sandbox node 'node-2')",
      }),
    ).toBeNull()
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        saveError: 'node_environment_profile_binding_disabled: flag required',
      }),
    ).toBe('node_environment_profile_binding_disabled: flag required')
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        runError: "Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'X'",
      }),
    ).toBe("Agent 'A' requires capabilities ['docker'] not declared by EnvironmentProfile 'X'")
    expect(
      selectNodeRunnerServerError({
        nodeId: 'node-1',
        saveError: "node_environment_profile_invalid: node '   ' environment_profile_id 'x' does not resolve",
      }),
    ).toBe("node_environment_profile_invalid: node '   ' environment_profile_id 'x' does not resolve")
  })
})
