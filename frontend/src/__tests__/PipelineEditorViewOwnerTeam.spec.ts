// FAR-2279: the pipeline editor's owner-team selector. Pins the team list,
// the None (org-wide) option, the PATCH wire shapes (id / explicit null) and
// loud failure on a refused write.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

const state = vi.hoisted(() => ({
  pipeline: {} as Record<string, unknown> | null,
  teams: [] as Array<{ id: string; name: string }>,
  // FAR-3055: the licence the plan bootstrap reports. `team` grants the
  // `identity` entitlement (teams), `community` does not.
  plan: 'team' as 'team' | 'community',
  // FAR-3055: model a plan source that settles WITHOUT a payload, so the
  // editor cannot know the licence and must fail open.
  planFails: false,
  teamsError: null as Record<string, unknown> | null,
  teamsRejects: false,
  teamsEmptyBody: false,
}))

// FAR-3055: the single plan bootstrap payload the editor resolves before it
// may touch the entitlement-gated team list. `granted=false` models Community.
function planBody(granted: boolean) {
  return {
    license: { tier: granted ? 'team' : 'community', expires_at: null, org_id: 'org-1' },
    dev_mode: false,
    flags: [],
    entitlements: [
      {
        key: 'identity',
        name: 'Identity',
        description: 'Single sign-on, SCIM provisioning and team RBAC',
        granted,
        flags: ['sso', 'scim', 'team_rbac'],
      },
    ],
  }
}

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../composables/useCurrentUser', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useCurrentUserMock(),
)

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    // The plan bootstrap the view resolves before deciding whether the team
    // list is even available (FAR-3055).
    routes: [
      {
        match: '/api/v1/plan',
        respond: () => {
          if (state.planFails) {
            // Settled without a payload (5xx / timeout shape): `loaded` stays
            // false, so the editor cannot know the licence.
            return Promise.resolve({ data: undefined, error: { status: 503, detail: 'plan unavailable' } })
          }
          return Promise.resolve({ data: planBody(state.plan === 'team'), error: undefined })
        },
      },
      {
        match: '/api/v1/teams',
        respond: () => {
          if (state.teamsRejects) {
            return Promise.reject(new Error('teams endpoint down'))
          }
          if (state.teamsError) {
            return Promise.resolve({ data: undefined, error: state.teamsError })
          }
          if (state.teamsEmptyBody) {
            return Promise.resolve({ data: undefined, error: undefined })
          }
          return Promise.resolve({ data: { items: state.teams, total: state.teams.length }, error: undefined })
        },
      },
    ],
    pipeline: () => ({ data: state.pipeline ? { ...state.pipeline } : null, error: undefined }),
  }),
)

import { api } from '../lib/api/client'
import { FEATURE_REQUIRED_TYPE } from '../lib/api/formatError'
import enUS from '../locales/en-US.js'
import PipelineEditorView from '../views/PipelineEditorView.vue'
import { usePlanStore } from '../stores/planStore'
import { useApiFns } from './helpers/pipelineEditorViewApi'
import {
  mountPipelineEditor,
  pipelineEditorRouter,
  setPipelineEditorRoute,
} from './helpers/pipelineEditorViewHarness'

const MESSAGES = enUS as unknown as { views: { PipelineEditorView: Record<string, string> } }

const ERROR = '[data-testid="pipeline-editor-owner-team-error"]'
const STATUS = '[data-testid="pipeline-editor-owner-team-status"]'

const TEAMS = [
  { id: 'team-a', name: 'Platform' },
  { id: 'team-b', name: 'Growth' },
]

async function mountEditor() {
  const wrapper = mountPipelineEditor({ tier: null, features: null })
  await flushPromises()
  await nextTick()
  // The editor resolves the plan snapshot before it may request the team list
  // (FAR-3055), so give both async legs a settle before assertions run.
  await flushPromises()
  return wrapper
}

function teamsGetCalls(): unknown[][] {
  return (api.GET as ReturnType<typeof vi.fn>)
    .mock.calls.filter((call: unknown[]) => String(call[0]).includes('/api/v1/teams'))
}

function planGetCalls(): unknown[][] {
  return (api.GET as ReturnType<typeof vi.fn>)
    .mock.calls.filter((call: unknown[]) => String(call[0]).includes('/api/v1/plan'))
}

// Mount the editor on a Pinia whose plan snapshot is ALREADY loaded, so the
// editor takes the "skip the plan fetch" arm of `loadOwnerTeamsIfEntitled`.
// `mountPipelineEditor` always builds a fresh store (loaded=false), so this
// arm cannot be reached through it.
async function mountEditorWithLoadedPlan(options: { granted: boolean }) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = usePlanStore()
  store.currentTier = options.granted ? 'team' : 'community'
  store.features = { pipeline_delete: true }
  store.loaded = true
  store.entitlements = [
    {
      key: 'identity',
      name: 'Identity',
      description: 'Single sign-on, SCIM provisioning and team RBAC',
      granted: options.granted,
      flags: ['sso', 'scim', 'team_rbac'],
    },
  ]
  const wrapper = mount(PipelineEditorView, {
    global: {
      plugins: [pinia, pipelineEditorRouter],
      stubs: {
        VueFlow: { template: '<div><slot /></div>' },
        Background: true,
        Controls: true,
      },
    },
  })
  await flushPromises()
  await nextTick()
  await flushPromises()
  return wrapper
}

// The owner-team control is the design-system AppSelect (PrimeVue Select), not
// a native <select>: options are declared through props and a choice is an
// `update:modelValue` emit on the inner Select.
function ownerTeamSelect(wrapper: Awaited<ReturnType<typeof mountEditor>>) {
  const found = wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-owner-team')
  expect(found, 'expected the owner-team AppSelect').toBeDefined()
  return found!
}

async function chooseOwnerTeam(
  wrapper: Awaited<ReturnType<typeof mountEditor>>,
  value: string,
): Promise<void> {
  ownerTeamSelect(wrapper).vm.$emit('update:modelValue', value)
  await flushPromises()
}

function ownerTeamOptions(wrapper: Awaited<ReturnType<typeof mountEditor>>) {
  return ownerTeamSelect(wrapper).props('options') as Array<{ value: string; label: string }>
}

function ownerTeamPatchBodies(): unknown[] {
  return vi
    .mocked(api.PATCH)
    .mock.calls.filter((c) => c[0] === '/api/v1/pipelines/{pipeline_id}')
    .map((c) => (c[1] as { body?: Record<string, unknown> }).body)
    .filter((body) => body !== undefined && 'owner_team_id' in body)
}

beforeEach(() => {
  vi.clearAllMocks()
  useApiFns.get.mockResolvedValue({ items: [] })
  useApiFns.post.mockResolvedValue({})
  state.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline', owner_team_id: null }
  state.teams = TEAMS
  state.plan = 'team'
  state.planFails = false
  state.teamsError = null
  state.teamsRejects = false
  state.teamsEmptyBody = false
  setPipelineEditorRoute()
})

describe('PipelineEditorView - owner team selector', () => {
  // FAR-3055: the team-list endpoint is gated on the `identity` entitlement, so
  // a Community plan must not issue the request at all (it would 402 and log a
  // console network error opening the editor). This is the prove-the-fix case:
  // the old unconditional fetch calls `/api/v1/teams` here.
  it('does not request the team list on a Community plan (no identity entitlement)', async () => {
    state.plan = 'community'
    const wrapper = await mountEditor()

    expect(teamsGetCalls()).toHaveLength(0)
    // The selector still renders, with only None: no teams exist to choose.
    expect(ownerTeamOptions(wrapper).map((o) => o.value)).toEqual([''])
    expect(wrapper.find(ERROR).exists()).toBe(false)
    wrapper.unmount()
  })

  it('requests the team list on a Team plan and populates the selector', async () => {
    const wrapper = await mountEditor()

    // Exactly one request: "a single fetch" is the property the gate
    // guarantees, so a second load would fail this even though it populates.
    expect(teamsGetCalls()).toHaveLength(1)
    expect(ownerTeamOptions(wrapper).map((o) => o.value)).toEqual(['', 'team-a', 'team-b'])
    wrapper.unmount()
  })

  it('skips the plan fetch when the plan is already loaded, still loads the team list once', async () => {
    const wrapper = await mountEditorWithLoadedPlan({ granted: true })

    // The already-resolved snapshot must not trigger a second `/api/v1/plan`
    // read from the editor (AppLayout owns the bootstrap).
    expect(planGetCalls()).toHaveLength(0)
    expect(teamsGetCalls()).toHaveLength(1)
    expect(ownerTeamOptions(wrapper).map((o) => o.value)).toEqual(['', 'team-a', 'team-b'])
    wrapper.unmount()
  })

  it('fails open when the plan never resolves: one team request, and a 402 stays silent', async () => {
    // The plan settled WITHOUT a payload (5xx/timeout), so the licence is
    // unknown. The editor must ask the endpoint anyway — exactly once — rather
    // than leaving the selector permanently empty.
    state.planFails = true
    state.teamsError = {
      type: FEATURE_REQUIRED_TYPE,
      title: 'Feature Not Available',
      status: 402,
      detail: 'identity entitlement required',
    }
    const wrapper = await mountEditor()

    expect(planGetCalls()).toHaveLength(1)
    expect(teamsGetCalls()).toHaveLength(1)
    // The fail-open 402 means "not available", not a failure: no banner, None only.
    expect(wrapper.find(ERROR).exists()).toBe(false)
    expect(ownerTeamOptions(wrapper).map((o) => o.value)).toEqual([''])
    wrapper.unmount()
  })

  it('swallows a 402 feature_required from the team list without an error banner', async () => {
    // The Teams plan grants `identity`, yet the server refuses the list with a
    // 402 (a plan snapshot the backend no longer honours). That is "not
    // available", not a failure worth showing to someone choosing a team.
    state.teamsError = {
      type: FEATURE_REQUIRED_TYPE,
      title: 'Feature Not Available',
      status: 402,
      detail: 'identity entitlement required',
    }
    const wrapper = await mountEditor()

    expect(wrapper.find(ERROR).exists()).toBe(false)
    expect(ownerTeamOptions(wrapper).map((o) => o.value)).toEqual([''])
    wrapper.unmount()
  })

  it('lists the visible teams after the None (org-wide) option', async () => {
    const wrapper = await mountEditor()

    const options = ownerTeamOptions(wrapper)
    expect(options.map((o) => o.label)).toEqual([
      MESSAGES.views.PipelineEditorView.owner_team_none,
      'Platform',
      'Growth',
    ])
    wrapper.unmount()
  })

  it('shows the stored owner team as the selected value', async () => {
    state.pipeline = { ...state.pipeline, owner_team_id: 'team-b' }
    const wrapper = await mountEditor()

    expect(ownerTeamSelect(wrapper).props('modelValue')).toBe('team-b')
    wrapper.unmount()
  })

  it('sends nothing while untouched', async () => {
    const wrapper = await mountEditor()

    expect(ownerTeamPatchBodies()).toHaveLength(0)
    wrapper.unmount()
  })

  it('PATCHes owner_team_id when a team is chosen and announces it', async () => {
    const wrapper = await mountEditor()

    await chooseOwnerTeam(wrapper, 'team-a')
    await flushPromises()

    expect(ownerTeamPatchBodies()).toEqual([{ owner_team_id: 'team-a' }])
    expect(wrapper.find(STATUS).text()).toContain('Platform')
    expect(wrapper.find(ERROR).exists()).toBe(false)
    wrapper.unmount()
  })

  it('warns that the graph needs a re-save when the server says connectors must rebind', async () => {
    vi.mocked(api.PATCH).mockImplementationOnce(() =>
      Promise.resolve({ data: { connector_rebind_required: true }, error: undefined } as never),
    )
    const wrapper = await mountEditor()

    await chooseOwnerTeam(wrapper, 'team-a')
    await flushPromises()

    expect(wrapper.find(STATUS).text()).toContain(
      MESSAGES.views.PipelineEditorView.owner_team_rebind_required,
    )
    wrapper.unmount()
  })

  it('sends an explicit null when cleared to None (org-wide)', async () => {
    state.pipeline = { ...state.pipeline, owner_team_id: 'team-a' }
    const wrapper = await mountEditor()

    await chooseOwnerTeam(wrapper, '')
    await flushPromises()

    expect(ownerTeamPatchBodies()).toEqual([{ owner_team_id: null }])
    expect(wrapper.find(STATUS).text()).toBe(MESSAGES.views.PipelineEditorView.owner_team_cleared)
    wrapper.unmount()
  })

  it('shows an alert and reverts the selection on a 422', async () => {
    state.pipeline = { ...state.pipeline, owner_team_id: 'team-a' }
    vi.mocked(api.PATCH).mockImplementationOnce(() =>
      Promise.resolve({
        data: undefined,
        error: { detail: 'environment_profile_binding_team_mismatch' },
      } as never),
    )
    const wrapper = await mountEditor()

    await chooseOwnerTeam(wrapper, 'team-b')
    await flushPromises()

    const error = wrapper.find(ERROR)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain('environment_profile_binding_team_mismatch')
    expect(ownerTeamSelect(wrapper).props('modelValue')).toBe('team-a')
    wrapper.unmount()
  })

  it('shows an alert when the team list cannot be loaded', async () => {
    state.teamsError = { detail: 'teams_unavailable' }
    const wrapper = await mountEditor()

    const error = wrapper.find(ERROR)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain('teams_unavailable')
    // The failed list must not render as a silent empty menu: None remains.
    expect(ownerTeamOptions(wrapper)).toHaveLength(1)
    wrapper.unmount()
  })

  it('shows an alert when the team request throws', async () => {
    state.teamsRejects = true
    const wrapper = await mountEditor()

    expect(wrapper.find(ERROR).text()).toContain('teams endpoint down')
    wrapper.unmount()
  })

  it('renders only the None option when the team list body is empty', async () => {
    state.teamsEmptyBody = true
    const wrapper = await mountEditor()

    expect(ownerTeamOptions(wrapper)).toHaveLength(1)
    expect(wrapper.find(ERROR).exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows an alert and reverts when the write fails on the wire', async () => {
    state.pipeline = { ...state.pipeline, owner_team_id: 'team-a' }
    vi.mocked(api.PATCH).mockImplementationOnce(() => Promise.reject(new Error('network down')))
    const wrapper = await mountEditor()

    await chooseOwnerTeam(wrapper, 'team-b')
    await flushPromises()

    const error = wrapper.find(ERROR)
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain('network down')
    expect(ownerTeamSelect(wrapper).props('modelValue')).toBe('team-a')
    wrapper.unmount()
  })

  it('labels a chosen team absent from the loaded list by its id', async () => {
    // A stored team the org list no longer returns must still be offered (and
    // labelled) rather than silently rendering as None.
    state.pipeline = { ...state.pipeline, owner_team_id: 'team-ghost' }
    const wrapper = await mountEditor()

    const ghostOption = ownerTeamOptions(wrapper).find((option) => option.value === 'team-ghost')
    expect(ghostOption, 'the unlisted stored team must stay offered').toBeDefined()

    await chooseOwnerTeam(wrapper, 'team-ghost')

    expect(ownerTeamPatchBodies()).toEqual([{ owner_team_id: 'team-ghost' }])
    expect(wrapper.find(STATUS).text()).toBe('Owner team set to team-ghost')
    wrapper.unmount()
  })

  it('still announces the outcome when no pipeline document is loaded', async () => {
    state.pipeline = null
    const wrapper = await mountEditor()

    await chooseOwnerTeam(wrapper, 'team-a')
    await flushPromises()

    expect(ownerTeamPatchBodies()).toEqual([{ owner_team_id: 'team-a' }])
    expect(wrapper.find(STATUS).text()).toContain('Platform')
    expect(wrapper.find(ERROR).exists()).toBe(false)
    wrapper.unmount()
  })
})
