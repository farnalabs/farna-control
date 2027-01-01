// FAR-2881: the run pages and HITL review surfaces offer an action only to an
// org role the backend accepts for it. The first block reads the backend
// permission registry so the frontend copy cannot drift unnoticed.
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

const session = vi.hoisted(() => ({ role: 'viewer' }))

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', () => ({
  decodeJwtPayload: () => ({ org_role: session.role }),
  principalSubject: () => null,
}))

import { getMock, postMock } from './helpers/runDetailViewApi'
import HitlReviewCard from '../components/hitl/HitlReviewCard.vue'
import type { HitlReview } from '../components/hitl/HitlReviewCard.vue'
import { resetHitlReviewState, useHitlReviewState } from '../composables/useHitlReviewState'
import { RUN_SURFACE_PERMISSION_ROLES } from '../composables/useRunSurfacePermissions'
import RunDetailView from '../views/RunDetailView.vue'
import RunsListView from '../views/RunsListView.vue'
import SettingsHitlReviewView from '../views/SettingsHitlReviewView.vue'

const registrySource = readFileSync(
  resolve(__dirname, '../../../backend/src/farna/auth/permissions.py'),
  'utf-8',
)

const GATE: HitlReview = {
  run_id: '550e8400-e29b-41d4-a716-446655440000',
  review_id: 'approval-gate-1',
  pipeline_id: '660e8400-e29b-41d4-a716-446655440001',
  pipeline_name: 'Reviewer Pipeline',
  label: 'Review the deploy plan',
  description: 'Check the plan before it ships',
  claimed_by: null,
  claimed_at: null,
  expires_at: null,
  decision: null,
  decision_at: null,
  context: {
    subject: 'Ship it',
    subject_parent: { comment: 'Ship it' },
    subject_leaf_key: 'comment',
    response_contract: { kind: 'choice', options: [{ id: 'a', label: 'Option A' }] },
  },
}

const stubs = { RouterLink: { template: '<a><slot /></a>' }, 'router-link': { template: '<a><slot /></a>' } }

let wrapper: VueWrapper | null = null

const has = (testid: string) => wrapper!.find(`[data-testid="${testid}"]`).exists()

const DECISION_CONTROLS = [
  'hitl-gate-approve',
  'hitl-gate-reject',
  'hitl-gate-notes',
  'hitl-gate-edit-subject',
  'hitl-gate-choice-options',
]

beforeEach(() => {
  vi.clearAllMocks()
  session.role = 'viewer'
  resetHitlReviewState()
  setActivePinia(createPinia())
  postMock.mockResolvedValue({ data: null, error: undefined })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
})

describe('run surface permission map', () => {
  it.each(Object.entries(RUN_SURFACE_PERMISSION_ROLES))(
    'requires the same minimum role for %s as the backend registry',
    (permission, role) => {
      const declared = new RegExp(`^\\s*"${permission.replaceAll('.', '\\.')}": "(\\w+)",`, 'm')
      expect(declared.exec(registrySource)?.[1]).toBe(role)
    },
  )
})

describe('HitlReviewCard role gates', () => {
  const mountCard = (gate: Partial<HitlReview> = {}) => {
    wrapper = mount(HitlReviewCard, { props: { gate: { ...GATE, ...gate } }, global: { stubs } })
  }
  const note = () => wrapper!.find('[data-testid="hitl-gate-role-note"]')

  it('offers a viewer no claim on a pending gate and keeps the briefing visible', () => {
    mountCard()

    expect(has('hitl-gate-claim')).toBe(false)
    expect(note().text()).toBe('Your role can view this review, but cannot claim, approve or reject it.')
    expect(wrapper!.text()).toContain('Check the plan before it ships')
  })

  it('offers a viewer no re-claim on a claimed gate', () => {
    mountCard({ claimed_by: 'someone' })

    expect(has('hitl-gate-reclaim')).toBe(false)
    expect(note().exists()).toBe(true)
  })

  it('offers a viewer no decision controls even when the session holds a claim token', () => {
    useHitlReviewState(GATE.run_id, GATE.review_id).setClaimToken('tok')
    mountCard({ claimed_by: 'me', claimed_by_me: true })

    expect(DECISION_CONTROLS.filter(has)).toStrictEqual([])
    expect(has('hitl-gate-reclaim')).toBe(false)
  })

  it('lets a runner claim but not decide, and says so', async () => {
    session.role = 'runner'
    postMock.mockResolvedValue({ data: { claim_token: 'tok', expires_at: '2026-01-01T00:00:00Z' }, error: undefined })
    mountCard()
    const expectedNote = 'Your role can claim this review, but only an operator or admin can approve or reject it.'
    expect(note().text()).toBe(expectedNote)

    await wrapper!.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()

    expect(DECISION_CONTROLS.filter(has)).toStrictEqual([])
    expect(note().text()).toBe(expectedNote)
    expect(wrapper!.find('[data-testid="hitl-gate-message"]').text()).toBe('Gate claimed.')
  })

  it('offers a runner re-claim on a claimed gate', () => {
    session.role = 'runner'
    mountCard({ claimed_by: 'me', claimed_by_me: true })

    expect(has('hitl-gate-reclaim')).toBe(true)
  })

  it.each(['operator', 'admin'])('offers an %s the claim and every decision control', async (role) => {
    session.role = role
    postMock.mockResolvedValue({ data: { claim_token: 'tok', expires_at: '2026-01-01T00:00:00Z' }, error: undefined })
    mountCard()
    expect(note().exists()).toBe(false)

    await wrapper!.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()

    expect(DECISION_CONTROLS.filter(has)).toStrictEqual(DECISION_CONTROLS)
    expect(note().exists()).toBe(false)
  })

  it.each([
    ['approved', { decision: 'approved' }],
    ['rejected', { decision: 'rejected' }],
    ['claimed by another reviewer', { claimed_by: 'other', claimed_by_me: false }],
  ])('shows no role note when the gate is %s', (_state, gate) => {
    mountCard(gate)

    expect(note().exists()).toBe(false)
  })
})

describe('SettingsHitlReviewView role gates', () => {
  const mountPage = async () => {
    getMock.mockImplementation((url: string) =>
      Promise.resolve({
        data: url === '/api/v1/hitl/reviews' ? { items: [GATE], total: 1 } : { items: [] },
        error: undefined,
      }),
    )
    wrapper = mount(SettingsHitlReviewView, { global: { plugins: [createPinia()], stubs } })
    await flushPromises()
  }
  const selectRow = async () => {
    await wrapper!.find('[data-testid="hitl-review-row-checkbox"]').setValue(true)
  }

  it('gives a viewer the queue with no selection, no bulk actions and an explanation', async () => {
    await mountPage()

    expect(wrapper!.find('[data-testid="hitl-review-node-name"]').text()).toBe('Review the deploy plan')
    expect(has('hitl-review-read-only-note')).toBe(true)
    expect(has('hitl-review-select-all')).toBe(false)
    expect(has('hitl-review-row-checkbox')).toBe(false)
    expect(has('hitl-review-bulk-bar')).toBe(false)
  })

  it('gives a runner selection and bulk claim but no bulk reject', async () => {
    session.role = 'runner'
    await mountPage()
    await selectRow()

    expect(has('hitl-review-read-only-note')).toBe(false)
    expect(has('hitl-review-select-all')).toBe(true)
    expect(has('hitl-review-bulk-claim')).toBe(true)
    expect(has('hitl-review-bulk-reject')).toBe(false)
  })

  it('gives an operator both bulk actions', async () => {
    session.role = 'operator'
    await mountPage()
    await selectRow()

    expect(has('hitl-review-bulk-claim')).toBe(true)
    expect(has('hitl-review-bulk-reject')).toBe(true)
  })
})

describe('RunDetailView role gates', () => {
  const mountRun = async (status: string) => {
    getMock.mockImplementation((url: string) => {
      const data: Record<string, unknown> = {
        '/api/v1/runs/{run_id}': { run_id: 'test-run-id', pipeline_id: 'p1', status, queue_priority: 5 },
        '/api/v1/runs/{run_id}/io': { node_telemetry: { build: { status: 'complete' } }, outputs_json: { build: {} } },
        '/api/v1/runs/{run_id}/hitl/pending': { reviews: [GATE] },
      }
      return Promise.resolve({ data: data[url] ?? null, error: undefined })
    })
    wrapper = mount(RunDetailView, { global: { plugins: [createPinia()], stubs } })
    await flushPromises()
  }

  it('shows a viewer an awaiting run with its gate but no stop or claim', async () => {
    await mountRun('awaiting_human')

    expect(has('hitl-gate-card')).toBe(true)
    expect(has('hitl-gate-claim')).toBe(false)
    expect(has('run-detail-cancel')).toBe(false)
  })

  it('offers a runner stop and claim on an awaiting run', async () => {
    session.role = 'runner'
    await mountRun('awaiting_human')

    expect(has('hitl-gate-claim')).toBe(true)
    expect(has('run-detail-cancel')).toBe(true)
  })

  it('offers a viewer no re-run and no prompt reveal on a finished run', async () => {
    await mountRun('complete')

    expect(has('run-rerun')).toBe(false)
    expect(has('run-detail-show-prompt')).toBe(false)
    expect(wrapper!.find('[title="Viewing prompts needs the runner role or higher."]').exists()).toBe(true)
  })

  it('offers a runner re-run and prompt reveal on a finished run', async () => {
    session.role = 'runner'
    await mountRun('complete')

    expect(has('run-rerun')).toBe(true)
    expect(has('run-detail-show-prompt')).toBe(true)
  })

  it('offers a viewer no evidence-pack export controls', async () => {
    await mountRun('complete')

    expect(has('run-detail-export-evidence-pack')).toBe(false)
    expect(has('run-detail-download-verification-key')).toBe(false)
    expect(has('run-detail-agent-activity-link')).toBe(false)
  })

  it('offers an operator no evidence-pack export controls (admin only)', async () => {
    session.role = 'operator'
    await mountRun('complete')

    expect(has('run-detail-export-evidence-pack')).toBe(false)
    expect(has('run-detail-download-verification-key')).toBe(false)
    expect(has('run-detail-agent-activity-link')).toBe(false)
  })

  it('offers an admin both evidence-pack export controls', async () => {
    session.role = 'admin'
    await mountRun('complete')

    expect(has('run-detail-export-evidence-pack')).toBe(true)
    expect(has('run-detail-download-verification-key')).toBe(true)
    expect(has('run-detail-agent-activity-link')).toBe(true)
  })
})

describe('RunsListView role gates', () => {
  const run = (run_id: string, status: string) => ({
    run_id,
    pipeline_id: 'p1',
    pipeline_name: 'Pipeline',
    status,
    queue_priority: 5,
    trigger_type: 'manual',
  })
  const mountList = async () => {
    getMock.mockResolvedValue({
      data: { items: [run('live', 'running'), run('done', 'complete')], total: 2, has_more: false },
      error: undefined,
    })
    wrapper = mount(RunsListView, { global: { plugins: [createPinia()], stubs } })
    await flushPromises()
  }

  it('lists runs for a viewer without stop or re-run', async () => {
    await mountList()

    expect(wrapper!.text()).toContain('Pipeline')
    expect(has('runs-list-cancel-live')).toBe(false)
    expect(has('runs-list-rerun-done')).toBe(false)
  })

  it('offers a runner stop and re-run', async () => {
    session.role = 'runner'
    await mountList()

    expect(has('runs-list-cancel-live')).toBe(true)
    expect(has('runs-list-rerun-done')).toBe(true)
  })
})
