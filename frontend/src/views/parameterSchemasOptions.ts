/**
 * Screen-only option lists for `ParameterSchemasView.vue`, extracted so the
 * view keeps within its complexity/line budget. Pure data and a
 * pure mapper — no state, no side effects.
 */

export const parameterTypeOptions = [
  { value: 'string', label: 'string' },
  { value: 'number', label: 'number' },
  { value: 'boolean', label: 'boolean' },
  { value: 'select', label: 'select' },
  { value: 'model_backend_ref', label: 'model_backend_ref' },
  { value: 'schema_ref', label: 'schema_ref' },
]

export const booleanOptions = [
  { value: undefined, label: '' },
  { value: true, label: 'true' },
  { value: false, label: 'false' },
]

export function parameterOptionValues(values: string[]) {
  return [{ value: undefined, label: '' }, ...values.map((value) => ({ value, label: value }))]
}
