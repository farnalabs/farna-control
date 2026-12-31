import { describe, expect, it } from 'vitest'
import {
  COMPONENTS_COMPATIBILITY_PATH,
  COMPONENTS_INVENTORY_PATH,
  MOCK_COMPONENTS_INVENTORY,
  componentsMockBody,
  mockCompatibilityReport,
} from '../../tests/e2e/setup/componentsMock'
import { isCompatibilityReport, isComponentsInventory } from '../lib/componentsInventory'

const component = MOCK_COMPONENTS_INVENTORY.components[0]
const declaration = component.compatibility[0]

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
  ['declared-stack-tuples', { ...MOCK_COMPONENTS_INVENTORY, declared_stack_tuples: null }],
  ['components-not-array', { ...MOCK_COMPONENTS_INVENTORY, components: null }],
  ['capability-deltas', { ...MOCK_COMPONENTS_INVENTORY, capability_deltas: null }],
  ['health-note', { ...MOCK_COMPONENTS_INVENTORY, curatorial_health_note: 1 }],
  ['component-not-record', { ...MOCK_COMPONENTS_INVENTORY, components: [null] }],
  ['component-id', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, id: 1 }] }],
  ['component-name', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, name: 1 }] }],
  ['component-status', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, status: 'missing' }] }],
  ['component-licence', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence: 1 }] }],
  ['component-licence-links', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, licence_links: null }] }],
  ['component-health', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, curatorial_health: null }] }],
  ['component-compatibility-missing', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: undefined }] }],
  ['declaration-not-record', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [null] }] }],
  ['declaration-stack-tuple', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_tuple: 1 }] }] }],
  ['declaration-stack-name', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_name: 1 }] }] }],
  ['declaration-stack-status-type', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_status: 1 }] }] }],
  ['declaration-stack-status-value', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, stack_status: 'unknown' }] }] }],
  ['declaration-status', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, status: 'maybe' }] }] }],
  ['declaration-compatible', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, compatible: 'yes' }] }] }],
  ['declaration-reference', { ...MOCK_COMPONENTS_INVENTORY, components: [{ ...component, compatibility: [{ ...declaration, reference: 1 }] }] }],
]

const validReport = mockCompatibilityReport('typescript-pnpm-vitest', '6.0.2')
const decision = (validReport.components as Array<Record<string, unknown>>)[0]

const invalidReports: Array<[string, unknown]> = [
  ['null', null],
  ['array', []],
  ['stack-tuple', { ...validReport, stack_tuple: 1 }],
  ['version', { ...validReport, version: 1 }],
  ['selection-allowed', { ...validReport, selection_allowed: 'yes' }],
  ['components-not-array', { ...validReport, components: null }],
  ['decision-not-record', { ...validReport, components: [null] }],
  ['decision-component-id', { ...validReport, components: [{ ...decision, component_id: 1 }] }],
  ['decision-component-name', { ...validReport, components: [{ ...decision, component_name: 1 }] }],
  ['decision-compatible', { ...validReport, components: [{ ...decision, compatible: 'yes' }] }],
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
