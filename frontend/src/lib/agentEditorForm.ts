/**
 * Pure form helpers for the Agent editor route.
 *
 * Extracted from AgentEditorView.vue so the view stays inside the frontend
 * complexity line budget. No Vue or API dependency: every function is a pure
 * input -> output transform the view and its unit tests can share.
 */

export interface SelectOption {
  value: string
  label: string
}

export interface AgentEditorFormState {
  name: string
  description: string
  slug: string
  kind: string
  harness: string
  model_class: string
  prompt_template: string
  model_backend_id: string | undefined
  input_schema_id: string | undefined
  output_schema_id: string | undefined
  template_id: string
  required_environment_capabilities: string
  agent_commands: string
  is_executable: boolean
}

export function initialAgentForm(): AgentEditorFormState {
  return {
    name: '',
    description: '',
    slug: '',
    kind: 'harness',
    harness: 'opencodev1',
    model_class: '',
    prompt_template: '',
    model_backend_id: undefined,
    input_schema_id: undefined,
    output_schema_id: undefined,
    template_id: '',
    required_environment_capabilities: '',
    agent_commands: '',
    is_executable: true,
  }
}

export const MAX_SLUG_LENGTH = 64

/** A canonical hyphenated slug (`agents/02` rejects any other shape). */
export const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/

/** A canonical hyphenated UUID, the form the API parses as ``uuid.UUID``. */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** Split a comma/whitespace separated string into a de-duplicated list. */
export function splitCapabilities(raw: string): string[] {
  const seen = new Set<string>()
  for (const part of raw.split(/[\s,]+/)) {
    const value = part.trim()
    if (value) seen.add(value)
  }
  return [...seen]
}

/** Split a newline separated block into the command list (null when empty). */
export function splitCommands(raw: string): string[] | null {
  const lines = raw
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0)
  return lines.length > 0 ? lines : null
}

export function slugify(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, MAX_SLUG_LENGTH)
    .replace(/-+$/, '')
}

export function normalizedSlug(name: string, slug: string): string | null {
  const typed = slug.trim()
  if (typed) return typed
  const derived = slugify(name)
  return derived.length > 0 ? derived : null
}

/**
 * The template id is a UUID foreign key to ``composite_templates.id``. The API
 * types it as ``uuid.UUID``, so a name such as "opencode" is a hard 422 rather
 * than a silently-nulled null. An empty value means "no template";
 * callers treat that as valid and send null.
 */
export function isValidTemplateId(raw: string): boolean {
  return UUID_RE.test(raw.trim())
}

export function normalizeTemplateId(raw: string): string | null {
  const value = raw.trim()
  return value.length > 0 ? value : null
}

export interface AgentFieldErrors {
  name: string
  description: string
  slug: string
  prompt_template: string
  model_backend_id: string
  input_schema_id: string
  output_schema_id: string
  template_id: string
  harness: string
  model_class: string
}

export interface AgentFieldErrorInput {
  submitted: boolean
  publishAttempted: boolean
  isCreate: boolean
  kind: string
  name: string
  description: string
  slug: string
  prompt_template: string
  model_backend_id: string | undefined
  input_schema_id: string | undefined
  output_schema_id: string | undefined
  template_id: string
  harness: string
  model_class: string
}

export function emptyFieldErrors(): AgentFieldErrors {
  return {
    name: '',
    description: '',
    slug: '',
    prompt_template: '',
    model_backend_id: '',
    input_schema_id: '',
    output_schema_id: '',
    template_id: '',
    harness: '',
    model_class: '',
  }
}

function requiredMessage(isValid: boolean, message: string): string {
  return isValid ? '' : message
}

function slugError(name: string, slug: string, translate: (key: string) => string): string {
  const derived = normalizedSlug(name, slug)
  if (derived !== null && derived.length <= MAX_SLUG_LENGTH && SLUG_RE.test(derived)) return ''
  return translate('views.AgentEditorView.slug_invalid')
}

export function templateIdError(raw: string, translate: (key: string) => string): string {
  const value = raw.trim()
  if (value.length === 0) return ''
  if (isValidTemplateId(value)) return ''
  return translate('views.AgentEditorView.template_id_invalid')
}

export function computeFieldErrors(
  input: AgentFieldErrorInput,
  translate: (key: string) => string,
): AgentFieldErrors {
  if (!input.submitted) return emptyFieldErrors()
  const publishOnly = input.publishAttempted && input.kind === 'harness'
  return {
    name: requiredMessage(input.name.trim().length > 0, translate('views.AgentEditorView.name_required')),
    description: requiredMessage(
      input.description.trim().length > 0,
      translate('views.AgentEditorView.description_required'),
    ),
    slug: slugError(input.name, input.slug, translate),
    prompt_template: requiredMessage(
      input.prompt_template.trim().length > 0,
      translate('views.AgentEditorView.prompt_template_required'),
    ),
    model_backend_id: requiredMessage(
      !input.isCreate || Boolean(input.model_backend_id),
      translate('views.AgentEditorView.model_backend_required'),
    ),
    input_schema_id: requiredMessage(
      !input.isCreate || Boolean(input.input_schema_id),
      translate('views.AgentEditorView.input_schema_required'),
    ),
    output_schema_id: requiredMessage(
      !input.isCreate || Boolean(input.output_schema_id),
      translate('views.AgentEditorView.output_schema_required'),
    ),
    template_id: templateIdError(input.template_id, translate),
    harness: requiredMessage(
      !publishOnly || Boolean(input.harness),
      translate('views.AgentEditorView.harness_required'),
    ),
    model_class: requiredMessage(
      !publishOnly || input.model_class.trim().length > 0,
      translate('views.AgentEditorView.model_class_required'),
    ),
  }
}
