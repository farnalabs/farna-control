/**
 * Option lists for the parameter-schema editor's type/default pickers,
 * extracted from `ParameterSchemasView.vue` (FAR-2943). Kept as plain data so
 * the view and its specs share one definition of each list.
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
