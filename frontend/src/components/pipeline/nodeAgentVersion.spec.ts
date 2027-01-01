import { describe, it, expect } from 'vitest'
import {
  findAgentVersion,
  isAgentValidationIssue,
  isAgentVersionErrorCode,
  isAgentVersionServerMessage,
  messageNamesDifferentNode,
  selectNodeAgentValidationMessages,
  selectedVersionNumber,
  type AgentVersionRecord,
  type GraphValidationIssue,
} from './nodeAgentVersion'

function issue(overrides: Partial<GraphValidationIssue> = {}): GraphValidationIssue {
  return {
    severity: 'error',
    code: 'agent_version_not_published',
    message: "agent_version_not_published: node 'sandbox-1' agent_version_id 'v1' is 'draft', not published",
    node_id: 'sandbox-1',
    ...overrides,
  }
}

function version(overrides: Partial<AgentVersionRecord> = {}): AgentVersionRecord {
  return {
    id: 'v1',
    organisation_id: 'org-1',
    agent_id: 'agent-1',
    version_no: 3,
    status: 'published',
    kind: 'harness',
    source: 'authored',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('nodeAgentVersion helpers', () => {
  it('classifies agent-version error codes and server messages only', () => {
    expect(isAgentVersionErrorCode('node_agent_version_invalid')).toBe(true)
    expect(isAgentVersionErrorCode(' AGENT_VERSION_NOT_PUBLISHED ')).toBe(true)
    expect(isAgentVersionErrorCode('agent_version_id')).toBe(true)
    expect(isAgentVersionErrorCode('agent_model_class_missing')).toBe(true)
    expect(isAgentVersionErrorCode('ENV_MISSING_CAPABILITIES')).toBe(false)
    expect(isAgentVersionErrorCode('')).toBe(false)
    expect(isAgentVersionErrorCode(null)).toBe(false)
    expect(isAgentVersionErrorCode(42)).toBe(false)

    expect(isAgentVersionServerMessage("agent_version_not_published: node 'x' is draft")).toBe(true)
    expect(isAgentVersionServerMessage('Agent version v1 is draft')).toBe(true)
    expect(isAgentVersionServerMessage("Node 'x' pinned harness version 'v1' model_class missing")).toBe(true)
    expect(isAgentVersionServerMessage('agent_version_id is required')).toBe(true)
    expect(isAgentVersionServerMessage('ENV_MISSING_CAPABILITIES: docker')).toBe(false)
    expect(isAgentVersionServerMessage('')).toBe(false)
    expect(isAgentVersionServerMessage('   ')).toBe(false)
    expect(isAgentVersionServerMessage(null)).toBe(false)
    expect(isAgentVersionServerMessage({})).toBe(false)
  })

  it('extracts and compares node ids named in server messages', () => {
    expect(messageNamesDifferentNode("node 'a' failed", 'b')).toBe(true)
    expect(messageNamesDifferentNode("node 'a' failed", 'a')).toBe(false)
    expect(messageNamesDifferentNode('global failure', 'a')).toBe(false)
    expect(messageNamesDifferentNode("node '' failed", 'a')).toBe(false)
    expect(messageNamesDifferentNode("nodes 'a' and 'b' failed", 'b')).toBe(false)
    expect(messageNamesDifferentNode("node \"a\" failed", 'a')).toBe(false)
  })

  it('matches only agent validation issues for the selected node', () => {
    expect(isAgentValidationIssue(null, 'sandbox-1')).toBe(false)
    expect(isAgentValidationIssue(issue(), 'sandbox-1')).toBe(true)
    expect(isAgentValidationIssue(issue({ node_id: 'sandbox-2' }), 'sandbox-1')).toBe(false)
    expect(isAgentValidationIssue(issue({ node_id: null, message: "node 'sandbox-1' agent version missing" }), 'sandbox-1')).toBe(true)
    expect(isAgentValidationIssue(issue({ node_id: null, message: "node 'sandbox-2' agent version missing" }), 'sandbox-1')).toBe(false)
    expect(isAgentValidationIssue(issue({ node_id: null, message: 'agent version missing' }), 'sandbox-1')).toBe(false)
    expect(
      isAgentValidationIssue(
        issue({ code: 'SANDBOX_MISSING_COMMAND', message: "node 'sandbox-1' agent version missing", node_id: 'sandbox-1' }),
        'sandbox-1',
      ),
    ).toBe(false)
    expect(
      isAgentValidationIssue(
        issue({ code: '', message: "node 'sandbox-1' agent version missing", node_id: null }),
        'sandbox-1',
      ),
    ).toBe(true)
    expect(
      isAgentValidationIssue(
        issue({ code: '', message: 'unrelated', node_id: null }),
        'sandbox-1',
      ),
    ).toBe(false)
    expect(
      isAgentValidationIssue(
        issue({ code: '', message: 'agent version with no node id', node_id: null }),
        'sandbox-1',
      ),
    ).toBe(false)
    expect(isAgentValidationIssue(issue({ code: null as unknown as string }), 'sandbox-1')).toBe(true)
    expect(
      isAgentValidationIssue(
        issue({ code: 'agent_version_kind_mismatch', node_id: null, message: null as unknown as string }),
        'sandbox-1',
      ),
    ).toBe(false)
  })

  it('collects unique server validation messages for the selected node', () => {
    const messages = selectNodeAgentValidationMessages({
      nodeId: 'sandbox-1',
      issues: [
        issue(),
        issue({ node_id: 'sandbox-2', message: "agent_version_kind_mismatch: node 'sandbox-2' wrong kind" }),
        issue({ node_id: 'sandbox-1', code: 'SANDBOX_MISSING_COMMAND', message: "node 'sandbox-1' missing command" }),
      ],
      saveError: "agent_version_kind_mismatch: node 'sandbox-1' kind mismatch",
      runError: "agent_version_kind_mismatch: node 'sandbox-1' kind mismatch",
    })
    expect(messages).toEqual([
      "agent_version_not_published: node 'sandbox-1' agent_version_id 'v1' is 'draft', not published",
      "agent_version_kind_mismatch: node 'sandbox-1' kind mismatch",
    ])
  })

  it('ignores non-agent errors and save/run errors naming another node', () => {
    expect(
      selectNodeAgentValidationMessages({
        nodeId: 'sandbox-1',
        issues: [],
        saveError: "SANDBOX_MISSING_COMMAND: node 'sandbox-1' requires a command",
        runError: "agent_version_not_published: node 'sandbox-2' is draft",
      }),
    ).toEqual([])
    expect(
      selectNodeAgentValidationMessages({
        nodeId: 'sandbox-1',
        saveError: 'null',
        runError: undefined,
      }),
    ).toEqual([])
    expect(
      selectNodeAgentValidationMessages({
        nodeId: 'sandbox-1',
        issues: [issue({ code: 'agent_version_kind_mismatch', node_id: 'sandbox-1', message: null as unknown as string })],
      }),
    ).toEqual([])
  })

  it('finds an exact version and resolves its version number without guessing', () => {
    const versions = [version({ id: 'v1', version_no: 3 })]
    expect(findAgentVersion(versions, 'v1')?.version_no).toBe(3)
    expect(findAgentVersion(versions, 'missing')).toBeNull()
    expect(findAgentVersion(versions, null)).toBeNull()
    expect(findAgentVersion(versions, '')).toBeNull()

    const agent = { id: 'agent-1', name: 'Reviewer', current_version_id: 'v1', current_version_no: 3 }
    expect(selectedVersionNumber(versions, agent, 'v1')).toBe(3)
    expect(selectedVersionNumber([], agent, 'v1')).toBe(3)
    expect(selectedVersionNumber(versions, { id: 'agent-1', name: 'Reviewer' }, 'v1')).toBe(3)
    expect(selectedVersionNumber([], null, 'v1')).toBeNull()
    expect(selectedVersionNumber([], agent, null)).toBeNull()
    expect(
      selectedVersionNumber([version({ id: 'v2', version_no: Number.NaN })], { ...agent, current_version_id: 'v2' }, 'v2'),
    ).toBe(3)
    expect(selectedVersionNumber([version({ id: 'v2', version_no: Number.NaN })], null, 'v2')).toBeNull()
  })
})
