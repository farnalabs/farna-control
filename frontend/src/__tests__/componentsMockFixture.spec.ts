import { describe, expect, it } from 'vitest'
import {
  COMPONENTS_COMPATIBILITY_PATH,
  COMPONENTS_INVENTORY_PATH,
  MOCK_COMPONENTS_INVENTORY,
  componentsMockBody,
} from '../../tests/e2e/setup/componentsMock'
import { isCompatibilityReport, isComponentsInventory } from '../lib/componentsInventory'

describe('Components E2E mock fixture and route matcher', () => {
  it('matches the production inventory guard at schema version 3 with compatibility declarations', () => {
    expect(isComponentsInventory(MOCK_COMPONENTS_INVENTORY)).toBe(true)
    expect(MOCK_COMPONENTS_INVENTORY.schema_version).toBe(3)
    expect(MOCK_COMPONENTS_INVENTORY.supported_stack_tuples.length).toBeGreaterThan(0)
    expect(MOCK_COMPONENTS_INVENTORY.declared_stack_tuples.length).toBeGreaterThan(0)
    for (const component of MOCK_COMPONENTS_INVENTORY.components) {
      expect(Array.isArray(component.compatibility)).toBe(true)
      expect(component.compatibility.length).toBeGreaterThan(0)
    }
  })

  it('rejects a stale inventory fixture missing schema version 3 or compatibility declarations', () => {
    expect(isComponentsInventory({ ...MOCK_COMPONENTS_INVENTORY, schema_version: 2 })).toBe(false)
    const componentWithoutCompatibility = {
      ...MOCK_COMPONENTS_INVENTORY.components[0],
      compatibility: undefined,
    }
    expect(
      isComponentsInventory({ ...MOCK_COMPONENTS_INVENTORY, components: [componentWithoutCompatibility] }),
    ).toBe(false)
  })

  it('serves the inventory for the exact inventory path and the report for the compatibility path', () => {
    const inventoryBody = componentsMockBody(COMPONENTS_INVENTORY_PATH)
    expect(isComponentsInventory(inventoryBody)).toBe(true)

    const params = new URLSearchParams({ stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' })
    const reportBody = componentsMockBody(COMPONENTS_COMPATIBILITY_PATH, params)
    expect(isCompatibilityReport(reportBody)).toBe(true)
    expect(isComponentsInventory(reportBody)).toBe(false)
    expect(reportBody).toMatchObject({ stack_tuple: 'typescript-pnpm-vitest', version: '6.0.2' })
  })

  it('does not swallow compatibility sub-paths or unrelated paths', () => {
    const selectionBody = componentsMockBody(`${COMPONENTS_COMPATIBILITY_PATH}/selection`)
    expect(selectionBody).toBeNull()
    expect(componentsMockBody('/api/v1/other')).toBeNull()
  })
})
