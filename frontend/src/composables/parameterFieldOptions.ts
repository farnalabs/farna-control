/**
 * Option vocabularies for the parameter-schema authoring forms.
 *
 * ParameterSchemasView renders the same control set in three places (schema
 * parameters, parameter-set values and the validate tab), so the type list,
 * the tri-state boolean vocabulary and the select-option mapper live here
 * rather than being repeated per block.
 */

/** The parameter types the schema editor offers, in display order. */
export const parameterTypeOptions = [
  { value: 'string', label: 'string' },
  { value: 'number', label: 'number' },
  { value: 'boolean', label: 'boolean' },
  { value: 'select', label: 'select' },
  { value: 'model_backend_ref', label: 'model_backend_ref' },
  { value: 'schema_ref', label: 'schema_ref' },
]

/** Tri-state boolean control: unset, true, false. */
export const booleanOptions = [
  { value: undefined, label: '' },
  { value: true, label: 'true' },
  { value: false, label: 'false' },
]

/** Options for a `select` parameter: the empty entry, then each allowed value. */
export function parameterOptionValues(values: string[]) {
  return [{ value: undefined, label: '' }, ...values.map((value) => ({ value, label: value }))]
}
