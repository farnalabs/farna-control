/**
 * Option lists for `views/ParameterSchemasView.vue`.
 *
 * Extracted from the SFC (which is at its complexity budget) as pure helpers so
 * the view stays within its line allowance. Behaviour is unchanged.
 */
export const booleanOptions = [
  { value: undefined, label: '' },
  { value: true, label: 'true' },
  { value: false, label: 'false' },
]

export function parameterOptionValues(values: string[]) {
  return [{ value: undefined, label: '' }, ...values.map((value) => ({ value, label: value }))]
}
