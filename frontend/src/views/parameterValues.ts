/**
 * Value accessors shared by the parameter-schema editor and the pipeline
 * editor.
 *
 * Extracted from `ParameterSchemasView.vue` to keep that view inside its
 * complexity budget: the view stores a parameter default, a set value and a
 * validation value in one union-typed slot, and each control is bound through
 * an accessor here that narrows to the kind its `param.type` branch proves.
 * `PipelineEditorView.vue` binds a node's parameter overrides through the same
 * accessors, so both editors narrow a stored value one way.
 */

/**
 * The runtime kinds a parameter default, set value or validation value can
 * hold. One storage slot serves every parameter type, so a value is a union;
 * each control is bound through an accessor below that narrows to the kind its
 * `param.type` branch proves.
 */
export type ParameterValue = string | number | boolean | null

/** A value map keyed by parameter name; `undefined` is an unset entry. */
export type ParameterValueMap = Record<string, ParameterValue | undefined>

/** The `typeof` names an editor slot may hold (`null` is checked separately). */
const STORABLE_VALUE_TYPES = new Set(['string', 'number', 'boolean'])

/** True when `value` is one of the kinds an editor slot stores. */
function isStorableValue(value: unknown): value is ParameterValue | undefined {
  return value === undefined || value === null || STORABLE_VALUE_TYPES.has(typeof value)
}

/**
 * The value a text or number control displays for a stored value. A boolean
 * never fits a text control, so it reads back as empty.
 */
export function textValue(value: ParameterValue | undefined): string | number | null {
  return typeof value === 'string' || typeof value === 'number' ? value : null
}

/** Store a control's emitted value for `name`, narrowed to a storable kind. */
export function setValue(values: ParameterValueMap, name: string, value: unknown): void {
  if (isStorableValue(value)) values[name] = value
}

/** Store a parameter's edited default value, narrowed the same way. */
export function setDefault(param: ParameterDef, value: unknown): void {
  if (isStorableValue(value)) param.default_value = value
}

/** Commit a native text control's input event into `values`. */
export function onTextInput(values: ParameterValueMap, name: string, event: Event): void {
  const target = event.target
  if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
    setValue(values, name, target.value)
  }
}

/** Narrow a wire value map (free-form JSON) to the kinds this editor binds. */
export function narrowValueMap(raw: Record<string, unknown> | null | undefined): ParameterValueMap {
  const narrowed: ParameterValueMap = {}
  for (const [key, value] of Object.entries(raw ?? {})) {
    if (isStorableValue(value)) narrowed[key] = value
  }
  return narrowed
}

export interface ParameterDef {
  name: string
  label?: string
  description?: string
  type: string
  required: boolean
  default_value?: ParameterValue
  multiline: boolean
  options?: string[]
  minimum?: number
  maximum?: number
  placeholder?: string
}
