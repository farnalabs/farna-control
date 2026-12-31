/**
 * Components inventory and compatibility route fixtures for the local mock API.
 *
 * Kept in its own module (not inline in fixtures.ts) so a Vitest spec can
 * validate the fixture against the production response guards and prove the
 * route matcher cannot shadow `/api/v1/components/compatibility` with the
 * inventory body.
 */

export const COMPONENTS_INVENTORY_PATH = '/api/v1/components'
export const COMPONENTS_COMPATIBILITY_PATH = '/api/v1/components/compatibility'

const SUPPORTED_STACK = {
  id: 'typescript-pnpm-vitest',
  name: 'TypeScript with pnpm and vitest',
  milestone: 'v1',
  status: 'supported',
  versions: {
    language: '6.0.2',
    toolchain: '12.31.0',
    package_manager: '12.31.0',
    test: '5.1.2',
    lint: '10.17.0',
  },
  support_window: 'Node 26 with TypeScript 6.0 through 6.x',
  repository_probe: 'Pass: the pnpm toolchain and commands are discovered with provenance',
  declined_outcome: 'Decline with a named reason shown in the wizard',
  proof_cell: 'typescript-pnpm-vitest-base',
  pending_reason: null,
}

const DECLARED_STACK = {
  id: 'python-uv-pytest',
  name: 'Python with uv and pytest',
  milestone: 'Beta',
  status: 'not_yet_supported',
  versions: {
    language: '3.12.4',
    toolchain: '0.11.13',
    package_manager: '0.11.13',
    test: '9.1.1',
    lint: '0.17.8',
  },
  support_window: 'Python 3.12 through 3.14',
  repository_probe: 'Pass: the uv toolchain and commands are discovered with provenance',
  declined_outcome: 'Decline with a named reason shown in the wizard',
  proof_cell: 'beta-reference-stack-base',
  pending_reason: 'A passing base end-to-end proof cell is not recorded yet.',
}

const PYTHON_COMPATIBILITY_REASON = 'The Python with uv and pytest stack tuple is not supported yet, so it cannot be used until its base end-to-end proof cell is recorded.'

const RECORD_FIELD_PROVENANCE = {
  stack_tuple: 'declared',
  stack_name: 'declared',
  stack_status: 'declared',
  stack_versions: 'declared',
  status: 'declared',
  compatible: 'derived',
  versions: 'declared',
  reason: 'declared',
  reference: 'derived',
}

const DECISION_FIELD_PROVENANCE = {
  component_id: 'declared',
  component_name: 'declared',
  compatible: 'derived',
  reason: 'derived',
  code: 'derived',
  declared_versions: 'declared',
  reference: 'derived',
}

export const MOCK_COMPONENTS_INVENTORY = {
  schema_version: 3,
  reference_stack: {
    id: 'beta-reference-stack',
    name: 'Beta reference stack',
    version: '1.0.0',
    stack_tuple: 'python-uv-pytest',
  },
  supported_stack_tuples: [SUPPORTED_STACK],
  declared_stack_tuples: [DECLARED_STACK],
  components: [
    {
      id: 'control_plane',
      name: 'Farna Control application',
      status: 'present',
      version: null,
      version_source: 'backend/pyproject.toml [project].version',
      digest: null,
      digest_pinned: false,
      licence: 'BUSL-1.1',
      licence_links: [
        {
          licence: 'BUSL-1.1',
          url: 'https://github.com/farnalabs/farna-control/blob/main/LICENSE',
        },
      ],
      pin_source: 'published image ghcr.io/farnalabs/farna-control',
      note: null,
      pending_reason: null,
      curatorial_health: { state: 'needs_attention', reasons: ['image digest is not pinned'] },
      compatibility: [
        {
          stack_tuple: 'python-uv-pytest',
          stack_name: 'Python with uv and pytest',
          stack_status: 'not_yet_supported',
          stack_versions: { language: '3.12.4', toolchain: '0.11.13', package_manager: '0.11.13', test: '9.1.1', lint: '0.17.8' },
          status: 'incompatible',
          compatible: false,
          versions: [],
          reason: PYTHON_COMPATIBILITY_REASON,
          reference: 'version_manifest.components.control_plane.compatibility:python-uv-pytest',
          provenance: 'declared',
          field_provenance: RECORD_FIELD_PROVENANCE,
        },
        {
          stack_tuple: 'typescript-pnpm-vitest',
          stack_name: 'TypeScript with pnpm and vitest',
          stack_status: 'supported',
          stack_versions: { language: '6.0.2', toolchain: '12.31.0', package_manager: '12.31.0', test: '5.1.2', lint: '10.17.0' },
          status: 'compatible',
          compatible: true,
          versions: ['6.0.2'],
          reason: null,
          reference: 'version_manifest.components.control_plane.compatibility:typescript-pnpm-vitest',
          provenance: 'declared',
          field_provenance: RECORD_FIELD_PROVENANCE,
        },
      ],
    },
  ],
  capability_deltas: [
    {
      port: 'tracker',
      contract_version: '1.0',
      adapter_identifier: 'linear',
      adapter_version: '1',
      capability: 'work_item.list',
      requirement: 'optional',
      reason: 'The tracker is addressed by issue reference and does not list work items.',
      effect: 'The run proceeds without work-item listing; ticket read, link and write remain available.',
      reference: 'version_manifest.capability_deltas:tracker:linear:work_item.list',
      source_identity: 'linear tracker',
    },
  ],
  curatorial_health_signal: 'curation_only',
  curatorial_health_note: 'Curatorial health is a curation signal about the component record, not a readiness assessment.',
}

export function mockCompatibilityReport(stackTuple: string, version: string): Record<string, unknown> {
  if (stackTuple === 'python-uv-pytest') {
    return {
      stack_tuple: 'python-uv-pytest',
      stack_name: 'Python with uv and pytest',
      stack_status: 'not_yet_supported',
      version,
      selection_allowed: false,
      components: [
        {
          component_id: 'control_plane',
          component_name: 'Farna Control application',
          compatible: false,
          reason:
            'Python with uv and pytest (python-uv-pytest) is not supported yet and cannot be used: A passing base end-to-end proof cell is not recorded yet.',
          code: 'component_compatibility.stack_not_supported',
          declared_versions: [],
          reference: '',
          provenance: 'declared',
          field_provenance: DECISION_FIELD_PROVENANCE,
        },
      ],
    }
  }
  return {
    stack_tuple: 'typescript-pnpm-vitest',
    stack_name: 'TypeScript with pnpm and vitest',
    stack_status: 'supported',
    version,
    selection_allowed: true,
    components: [
      {
        component_id: 'control_plane',
        component_name: 'Farna Control application',
        compatible: true,
        reason: null,
        code: null,
        declared_versions: ['6.0.2'],
        reference: 'version_manifest.components.control_plane.compatibility:typescript-pnpm-vitest',
        provenance: 'declared',
        field_provenance: DECISION_FIELD_PROVENANCE,
      },
    ],
  }
}

/**
 * Exact-pathname matcher for the Components mock routes. Returns null when the
 * pathname is not one of these routes, so a sub-path such as
 * `/api/v1/components/compatibility` is never swallowed by the inventory route
 * (and the inventory route is never swallowed by a compatibility check).
 */
export function componentsMockBody(pathname: string, searchParams?: URLSearchParams): unknown | null {
  if (pathname === COMPONENTS_INVENTORY_PATH) return MOCK_COMPONENTS_INVENTORY
  if (pathname === COMPONENTS_COMPATIBILITY_PATH) {
    const stackTuple = searchParams?.get('stack_tuple') ?? 'typescript-pnpm-vitest'
    const version = searchParams?.get('version') ?? '6.0.2'
    return mockCompatibilityReport(stackTuple, version)
  }
  return null
}
