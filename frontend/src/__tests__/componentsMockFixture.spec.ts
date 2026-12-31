import { describe, expect, it } from 'vitest'
import {
  COMPONENTS_COMPATIBILITY_PATH,
  COMPONENTS_INVENTORY_PATH,
  MOCK_COMPONENTS_INVENTORY,
  componentsMockBody,
  mockCompatibilityReport,
} from '../../tests/e2e/setup/componentsMock'
import licenceUrlCases from '../../tests/fixtures/componentsLicenceUrls.json'
import { isCompatibilityReport, isComponentsInventory, isSafeLicenceUrl } from '../lib/componentsInventory'

const component = MOCK_COMPONENTS_INVENTORY.components[0]
const declaration = component.compatibility[0]
const compatibleDeclaration = component.compatibility[1]
const supportedStack = MOCK_COMPONENTS_INVENTORY.supported_stack_tuples[0]
const declaredStack = MOCK_COMPONENTS_INVENTORY.declared_stack_tuples[0]
const delta = MOCK_COMPONENTS_INVENTORY.capability_deltas[0]

const invalidInventories: Array<[string, unknown]> = [
  ['null', null],
  ['array', []],
  ['string', 'inventory'],
  ['schema-version', { ...MOCK_COMPONENTS_INVENTORY, schema_version: 2 }],
  ['reference-stack-not-record', { ...MOCK_COMPONENTS_INVENTORY, reference_stack: null }],
  ['reference-stack-id', { ...MOCK_COMPONENTS_INVENTORY, reference_stack: { ...MOCK_COMPONENTS_INVENTORY.reference_stack, id: 1 } }],
  ['reference-stack-name', { ...MOCK_COMPONENTS_INVENTORY, reference_stack: { ...MOCK_COMPONENTS_INVENTORY.reference_stack, name: 1 } }],
  ['reference-stack-version', { ...MOCK_COMPONENTS_INVENTORY, reference_stack: { ...MOCK_COMPONENTS_INVENTORY.reference_stack, version: 1 } }],
  ['reference-stack-tuple', { ...MOCK_COMPONENTS_INVENTORY, reference_stack: { ...MOCK_COMPONENTS_INVENTORY.reference_stack, stack_tuple: 1 } }],
  ['supported-stack-tuples', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: null }],
  ['supported-stack-entry-not-record', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [null] }],
  ['supported-stack-id', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, id: 1 }] }],
  ['supported-stack-name', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, name: 1 }] }],
  ['supported-stack-milestone', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, milestone: 1 }] }],
  ['supported-stack-milestone-value', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, milestone: 'Bogus' }] }],
  ['supported-stack-blank-id', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, id: ' ' }] }],
  ['supported-stack-blank-name', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, name: ' ' }] }],
  ['supported-stack-status', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, status: 'unknown' }] }],
  ['supported-stack-versions', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, versions: 'bad' }] }],
  ['supported-stack-version-value', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, versions: { language: 5 } }] }],
  ['supported-stack-partition', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [declaredStack] }],
  ['supported-stack-duplicate', { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [supportedStack, supportedStack] }],
  ['stack-duplicate-across-lists', { ...MOCK_COMPONENTS_INVENTORY, declared_stack_tuples: [{ ...declaredStack, id: supportedStack.id }] }],
  ['declared-stack-tuples', { ...MOCK_COMPONENTS_INVENTORY, declared_stack_tuples: null }],
  ['declared-stack-entry-not-record', { ...MOCK_COMPONENTS_INVENTORY, declared_stack_tuples: [null] }],
  ['declared-stack-partition', { ...MOCK_COMPONENTS_INVENTORY, declared_stack_tuples: [supportedStack] }],
  ['components-not-array', { ...MOCK_COMPONENTS_INVENTORY, components: null }],
  ['capability-deltas-not-array', { ...MOCK_COMPONENTS_INVENTORY, capability_deltas: null }],
  ['capability-delta-not-record', { ...MOCK_COMPONENTS_INVENTORY, capability_deltas: [null] }],
  ['capability-delta-field-type', { ...MOCK_COMPONENTS_INVENTORY, capability_deltas: [{ ...delta, effect: 1 }] }],
  ['capability-delta-requirement-value', { ...MOCK_COMPONENTS_INVENTORY, capability_deltas: [{ ...delta, requirement: 'mandatory' }] }],
  ['curatorial-health-signal', { ...MOCK_COMPONENTS_INVENTORY, curatorial_health_signal: 'other' }],
  ['health-note', { ...MOCK_COMPONENTS_INVENTORY, curatorial_health_note: 1 }],
  ['component-not-record', { ...MOCK_COMPONENTS_INVENTORY, components: [null] }],
  ['component-id', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, id: 1 }] }],
  ['component-name', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, name: 1 }] }],
  ['component-status', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, status: 'missing' }] }],
  ['component-digest-pinned', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, digest_pinned: 'yes' }] }],
  ['component-blank-id', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, id: ' ' }] }],
  ['component-blank-name', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, name: ' ' }] }],
  ['component-optional-version-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, version: 123 }] }],
  ['component-optional-digest-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, digest: {} }] }],
  ['component-optional-pending-reason-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, pending_reason: [] }] }],
  ['component-pending-without-reason', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, status: 'pending', pending_reason: null, curatorial_health: { state: 'pending', reasons: ['pending'] } }] }],
  ['component-pending-with-complete-health', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, status: 'pending', pending_reason: 'pending', curatorial_health: { state: 'complete', reasons: [] } }] }],
  ['component-present-with-pending-health', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, pending_reason: 'pending', curatorial_health: { state: 'pending', reasons: ['pending'] } }] }],
  ['component-licence', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence: 1 }] }],
  ['component-blank-licence', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence: ' ' }] }],
  ['component-licence-links', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: null }] }],
  ['component-licence-links-empty', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [] }] }],
  ['component-licence-link-not-record', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [null] }] }],
  ['component-licence-link-licence', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 1, url: 'https://example.com' }] }] }],
  ['component-licence-link-blank-licence', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: ' ', url: 'https://example.com' }] }] }],
  ['component-licence-link-url', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 1 }] }] }],
  ['component-licence-link-url-null', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: null }] }] }],
  ['component-licence-link-url-blank', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: '   ' }] }] }],
  ['component-licence-link-url-scheme', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 'javascript:alert(1)' }] }] }],
  ['component-licence-link-url-double-slash', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: '//evil.example' }] }] }],
  ['component-licence-link-url-backslash', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: '/\\evil.example' }] }] }],
  ['component-licence-link-url-tab', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: '/\t/evil.example' }] }] }],
  ['component-licence-link-url-empty-host', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 'https:///' }] }] }],
  ['component-licence-link-url-triple-slash', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 'https:///evil.example' }] }] }],
  ['component-licence-link-url-quad-slash', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 'https:////evil.example' }] }] }],
  ['component-licence-link-url-bad-percent', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 'https://%' }] }] }],
  ['component-licence-link-url-missing-host', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: 'https://?x' }] }] }],
  ['component-licence-link-url-wrapped', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: [{ licence: 'MIT', url: ' https://example.com' }] }] }],
  ['component-health', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, curatorial_health: null }] }],
  ['component-health-state', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, curatorial_health: { state: 1, reasons: [] } }] }],
  ['component-health-state-value', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, curatorial_health: { state: 'bogus', reasons: [] } }] }],
  ['component-health-reasons', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, curatorial_health: { state: 'complete', reasons: null } }] }],
  ['component-health-reason-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, curatorial_health: { state: 'complete', reasons: [1] } }] }],
  ['component-compatibility-missing', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: undefined }] }],
  ['declaration-not-record', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [null] }] }],
  ['declaration-stack-tuple', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_tuple: 1 }] }] }],
  ['declaration-stack-name', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_name: 1 }] }] }],
  ['declaration-stack-status-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_status: 1 }] }] }],
  ['declaration-stack-status-value', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_status: 'unknown' }] }] }],
  ['declaration-status', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, status: 'maybe' }] }] }],
  ['declaration-compatible', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, compatible: 'yes' }] }] }],
  ['declaration-compatible-mismatch', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...compatibleDeclaration, status: 'incompatible' }] }] }],
  ['declaration-compatible-unsupported', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...compatibleDeclaration, stack_tuple: 'python-uv-pytest', stack_status: 'not_yet_supported' }] }] }],
  ['declaration-stack-status-mismatch', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_status: 'supported' }] }] }],
  ['declaration-stack-name-mismatch', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_name: 'Other stack' }, compatibleDeclaration] }] }],
  ['declaration-blank-stack-name', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_name: ' ' }, compatibleDeclaration] }] }],
  ['declaration-blank-reference', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, reference: ' ' }, compatibleDeclaration] }] }],
  ['declaration-stack-versions-mismatch', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_versions: { ...declaration.stack_versions, language: '9.9.9' } }, compatibleDeclaration] }] }],
  ['declaration-stack-versions-keys', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_versions: { language: '3.12.4' } }, compatibleDeclaration] }] }],
  ['declaration-stack-versions-extra-key', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_versions: { ...declaration.stack_versions, extra: '1.0.0' } }, compatibleDeclaration] }] }],
  ['declaration-stack-versions-missing', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_versions: undefined }, compatibleDeclaration] }] }],
  ['declaration-unknown-stack-tuple', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_tuple: 'unknown-stack' }, compatibleDeclaration] }] }],
  ['declaration-compatible-empty-versions', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [declaration, { ...compatibleDeclaration, versions: [] }] }] }],
  ['declaration-compatible-blank-version', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [declaration, { ...compatibleDeclaration, versions: [''] }] }] }],
  ['declaration-compatible-duplicate-version', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [declaration, { ...compatibleDeclaration, versions: ['6.0.2', '6.0.2'] }] }] }],
  ['declaration-compatible-with-reason', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [declaration, { ...compatibleDeclaration, reason: 'declared reason' }] }] }],
  ['declaration-incompatible-with-versions', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, versions: ['3.12.4'] }, compatibleDeclaration] }] }],
  ['declaration-incompatible-missing-reason', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, reason: null }, compatibleDeclaration] }] }],
  ['declaration-incompatible-blank-reason', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, reason: '   ' }, compatibleDeclaration] }] }],
  ['declaration-missing-stack-tuple', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [compatibleDeclaration] }] }],
  ['declaration-duplicate-stack-tuple', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [declaration, compatibleDeclaration, compatibleDeclaration] }] }],
  ['component-duplicate-id', { ...MOCK_COMPONENTS_INVENTORY, components: [component, component] }],
  ['declaration-versions', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, versions: null }] }] }],
  ['declaration-version-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, versions: [1] }] }] }],
  ['declaration-reference', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, reference: 1 }] }] }],
  ['declaration-provenance', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, provenance: 'inferred' }] }] }],
  ['declaration-field-provenance-not-record', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, field_provenance: null }] }] }],
  ['declaration-field-provenance-collapsed', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, field_provenance: { ...declaration.field_provenance, compatible: 'declared' } }] }] }],
  ['declaration-field-provenance-extra', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, field_provenance: { ...declaration.field_provenance, extra: 'declared' } }] }] }],
  ['declaration-stack-versions', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_versions: 'bad' }] }] }],
  ['declaration-stack-version-value', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_versions: { language: 5 } }] }] }],
  ['declaration-reason', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, reason: 1 }] }] }],
]

for (const field of ['support_window', 'repository_probe', 'declined_outcome', 'proof_cell', 'pending_reason']) {
  invalidInventories.push([
    `supported-stack-${field}-type`,
    { ...MOCK_COMPONENTS_INVENTORY, supported_stack_tuples: [{ ...supportedStack, [field]: 123 }] },
  ])
}

const deltaFields = [
  'port',
  'contract_version',
  'adapter_identifier',
  'adapter_version',
  'capability',
  'requirement',
  'reason',
  'effect',
  'reference',
  'source_identity',
]
for (const field of deltaFields) {
  const brokenDelta: Record<string, unknown> = { ...delta }
  delete brokenDelta[field]
  invalidInventories.push([
    `capability-delta-missing-${field}`,
    { ...MOCK_COMPONENTS_INVENTORY, capability_deltas: [brokenDelta] },
  ])
}

const validReport = mockCompatibilityReport('typescript-pnpm-vitest', '6.0.2')
const decision = (validReport.components as Array<Record<string, unknown>>)[0]

const invalidReports: Array<[string, unknown]> = [
  ['null', null],
  ['array', []],
  ['stack-tuple', { ...validReport, stack_tuple: 1 }],
  ['stack-name', { ...validReport, stack_name: 1 }],
  ['stack-status-type', { ...validReport, stack_status: 1 }],
  ['stack-status-value', { ...validReport, stack_status: 'unknown' }],
  ['version', { ...validReport, version: 1 }],
  ['selection-allowed', { ...validReport, selection_allowed: 'yes' }],
  ['components-not-array', { ...validReport, components: null }],
  ['decision-not-record', { ...validReport, components: [null] }],
  ['decision-component-id', { ...validReport, components: [{ ...decision, component_id: 1 }] }],
  ['decision-component-name', { ...validReport, components: [{ ...decision, component_name: 1 }] }],
  ['decision-compatible', { ...validReport, components: [{ ...decision, compatible: 'yes' }] }],
  ['decision-reason', { ...validReport, components: [{ ...decision, reason: 1 }] }],
  ['decision-code', { ...validReport, components: [{ ...decision, code: 1 }] }],
  ['decision-declared-versions', { ...validReport, components: [{ ...decision, declared_versions: null }] }],
  ['decision-declared-version-type', { ...validReport, components: [{ ...decision, declared_versions: [1] }] }],
  ['decision-reference', { ...validReport, components: [{ ...decision, reference: 1 }] }],
  ['decision-provenance', { ...validReport, components: [{ ...decision, provenance: 'inferred' }] }],
  ['decision-field-provenance-not-record', { ...validReport, components: [{ ...decision, field_provenance: null }] }],
  ['decision-field-provenance-collapsed', { ...validReport, components: [{ ...decision, field_provenance: { ...(decision.field_provenance as Record<string, unknown>), compatible: 'declared' } }] }],
  ['decision-field-provenance-extra', { ...validReport, components: [{ ...decision, field_provenance: { ...(decision.field_provenance as Record<string, unknown>), extra: 'declared' } }] }],
  ['decision-compatible-on-unsupported-stack', { ...validReport, stack_status: 'not_yet_supported' }],
  ['decision-compatible-on-null-status', { ...validReport, stack_status: null }],
]

describe('Components E2E mock fixture and route matcher', () => {
  it('matches the production inventory guard at schema version 3 with compatibility declarations', () => {
    expect(isComponentsInventory(MOCK_COMPONENTS_INVENTORY)).toBe(true)
    expect(MOCK_COMPONENTS_INVENTORY.schema_version).toBe(3)
    expect(MOCK_COMPONENTS_INVENTORY.supported_stack_tuples.length).toBeGreaterThan(0)
    expect(MOCK_COMPONENTS_INVENTORY.declared_stack_tuples.length).toBeGreaterThan(0)
    for (const item of MOCK_COMPONENTS_INVENTORY.components) {
      expect(Array.isArray(item.compatibility)).toBe(true)
      expect(item.compatibility.length).toBeGreaterThan(0)
    }
  })

  it('accepts a stack tuple that omits the optional versions object and null version values when no components declare it', () => {
    const minimalTuple = { ...supportedStack }
    delete (minimalTuple as { versions?: unknown }).versions
    expect(
      isComponentsInventory({
        ...MOCK_COMPONENTS_INVENTORY,
        supported_stack_tuples: [minimalTuple],
        components: [],
      }),
    ).toBe(true)
    expect(
      isComponentsInventory({
        ...MOCK_COMPONENTS_INVENTORY,
        supported_stack_tuples: [{ ...supportedStack, versions: { language: null } }],
        components: [],
      }),
    ).toBe(true)
  })

  it('accepts a declared stack with an empty component list when there are no components', () => {
    expect(
      isComponentsInventory({
        ...MOCK_COMPONENTS_INVENTORY,
        components: [],
      }),
    ).toBe(true)
  })

  it('classifies safe and unsafe licence link URLs using the shared parity cases', () => {
    expect(isSafeLicenceUrl(null)).toBe(false)
    expect(isSafeLicenceUrl(undefined)).toBe(false)
    for (const url of licenceUrlCases.valid) {
      expect(isSafeLicenceUrl(url), url).toBe(true)
    }
    for (const url of licenceUrlCases.invalid) {
      expect(isSafeLicenceUrl(url), url).toBe(false)
    }
  })

  for (const [label, candidate] of invalidInventories) {
    it(`rejects a stale or incomplete inventory fixture: ${label}`, () => {
      expect(isComponentsInventory(candidate)).toBe(false)
    })
  }

  for (const [label, candidate] of invalidReports) {
    it(`rejects a stale or incomplete compatibility report fixture: ${label}`, () => {
      expect(isCompatibilityReport(candidate)).toBe(false)
    })
  }

  it('serves the inventory for the exact inventory path and the report for the compatibility path', () => {
    const inventoryBody = componentsMockBody(COMPONENTS_INVENTORY_PATH)
    expect(isComponentsInventory(inventoryBody)).toBe(true)

    const params = new URLSearchParams({ stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' })
    const reportBody = componentsMockBody(COMPONENTS_COMPATIBILITY_PATH, params)
    expect(isCompatibilityReport(reportBody)).toBe(true)
    expect(isComponentsInventory(reportBody)).toBe(false)
    expect(reportBody).toMatchObject({ stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' })
  })

  it('falls back to a valid supported-stack report when compatibility query parameters are absent', () => {
    const noParams = componentsMockBody(COMPONENTS_COMPATIBILITY_PATH)
    expect(isCompatibilityReport(noParams)).toBe(true)
    expect(noParams).toMatchObject({ stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' })

    const emptyParams = componentsMockBody(COMPONENTS_COMPATIBILITY_PATH, new URLSearchParams())
    expect(isCompatibilityReport(emptyParams)).toBe(true)
    expect(emptyParams).toMatchObject({ stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' })
  })

  it('rejects a report whose stack status disagrees with the loaded inventory stack tuples', () => {
    const stackStatuses = new Map([
      ['typescript-pnpm-vitest', 'supported'],
      ['python-uv-pytest', 'not_yet_supported'],
    ])
    expect(isCompatibilityReport(validReport, stackStatuses)).toBe(true)
    expect(isCompatibilityReport(validReport, stackStatuses, 'typescript-pnpm-vitest', '6.0.2')).toBe(true)
    expect(isCompatibilityReport(validReport, stackStatuses, 'python-uv-pytest', '3.12.4')).toBe(false)
    expect(isCompatibilityReport(validReport, stackStatuses, 'typescript-pnpm-vitest', '9.9.9')).toBe(false)
    const stale = {
      ...validReport,
      stack_tuple: 'python-uv-pytest',
      stack_status: 'supported',
    }
    expect(isCompatibilityReport(stale, stackStatuses)).toBe(false)
    const unknownSupported = { ...validReport, stack_tuple: 'unknown', stack_status: 'supported' }
    expect(isCompatibilityReport(unknownSupported, stackStatuses)).toBe(false)
    const unknownNull = {
      ...validReport,
      stack_tuple: 'unknown',
      stack_status: null,
      components: [{ ...decision, compatible: false }],
    }
    expect(isCompatibilityReport(unknownNull, stackStatuses)).toBe(true)
  })

  it('returns an unsupported-stack report for the declared Python tuple', () => {
    const pythonReport = mockCompatibilityReport('python-uv-pytest', '3.12.4')
    expect(isCompatibilityReport(pythonReport)).toBe(true)
    expect(pythonReport).toMatchObject({ stack_tuple: 'python-uv-pytest', stack_status: 'not_yet_supported' })
  })

  it('does not swallow compatibility sub-paths or unrelated paths', () => {
    const selectionBody = componentsMockBody(`${COMPONENTS_COMPATIBILITY_PATH}/selection`)
    expect(selectionBody).toBeNull()
    expect(componentsMockBody('/api/v1/other')).toBeNull()
  })
})
