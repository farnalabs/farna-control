<template>
  <div class="page-wide space-y-6" data-testid="components-page">
    <PageHeader
      :title="$t('views.ComponentsView.title')"
      :subtitle="$t('views.ComponentsView.subtitle')"
    />

    <p class="max-w-3xl text-sm text-muted-foreground" data-testid="components-intro">
      {{ $t('views.ComponentsView.intro') }}
    </p>

    <div
      v-if="loading"
      class="flex items-center justify-center gap-3 py-8 text-sm text-muted-foreground"
      aria-live="polite"
      data-testid="components-loading"
    >
      <LoadingSpinner :padded="false" size="sm" />
      <span>{{ $t('views.ComponentsView.loading') }}</span>
    </div>

    <ErrorAlert
      v-else-if="loadError"
      data-testid="components-error"
      :message="$t('views.ComponentsView.load_error', { error: loadError })"
      :on-retry="load"
      retry-test-id="components-retry"
    />

    <template v-else-if="inventory">
      <BaseCard as="section" padding="lg" data-testid="components-reference-stack">
        <CardHeader
          heading-level="h2"
          :title="$t('views.ComponentsView.reference_stack_title')"
          :description="$t('views.ComponentsView.reference_stack_help')"
        />
        <dl class="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.stack_name') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="components-reference-stack-name">
              {{ inventory.reference_stack.name }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.stack_version') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="components-reference-stack-version">
              {{ inventory.reference_stack.version }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.stack_tuple') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="components-stack-tuple">
              {{ inventory.reference_stack.stack_tuple }}
            </dd>
          </div>
        </dl>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="components-supported-stack-tuples">
        <CardHeader
          heading-level="h2"
          :title="$t('views.ComponentsView.supported_stack_tuples_title')"
          :description="$t('views.ComponentsView.supported_stack_tuples_help')"
        />
        <p
          v-if="inventory.supported_stack_tuples.length === 0"
          class="mt-3 text-sm text-muted-foreground"
          data-testid="components-supported-stack-tuples-empty"
        >
          {{ $t('views.ComponentsView.supported_stack_tuples_empty') }}
        </p>
        <ul v-else class="mt-4 space-y-3">
          <li
            v-for="tuple in inventory.supported_stack_tuples"
            :key="tuple.id"
            class="rounded-lg border border-border p-3 text-sm"
            :data-testid="`components-stack-tuple-${tuple.id}`"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-medium" data-testid="components-stack-tuple-name">{{ tuple.name }}</span>
              <code class="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{{ tuple.id }}</code>
              <Badge variant="success" data-testid="components-stack-tuple-status">
                {{ $t('views.ComponentsView.stack_status_supported') }}
              </Badge>
            </div>
            <dl class="mt-3 grid grid-cols-2 gap-2 text-xs sm:grid-cols-5">
              <div v-for="key in TUPLE_VERSION_KEYS" :key="key">
                <dt class="font-medium text-muted-foreground">{{ tupleVersionLabel(key) }}</dt>
                <dd class="mt-0.5 font-mono" data-testid="components-stack-tuple-version">
                  {{ tuple.versions?.[key] ?? $t('views.ComponentsView.not_recorded') }}
                </dd>
              </div>
            </dl>
            <p v-if="tuple.support_window" class="mt-3 text-xs text-muted-foreground">
              <span class="font-medium">{{ $t('views.ComponentsView.support_window') }}:</span>
              {{ tuple.support_window }}
            </p>
            <p v-if="tuple.proof_cell" class="mt-1 text-xs text-muted-foreground">
              <span class="font-medium">{{ $t('views.ComponentsView.proof_cell') }}:</span>
              <code class="font-mono">{{ tuple.proof_cell }}</code>
            </p>
          </li>
        </ul>
      </BaseCard>

      <BaseCard v-if="inventory.declared_stack_tuples.length > 0" as="section" padding="lg" data-testid="components-declared-stack-tuples">
        <CardHeader
          heading-level="h2"
          :title="$t('views.ComponentsView.declared_stack_tuples_title')"
          :description="$t('views.ComponentsView.declared_stack_tuples_help')"
        />
        <ul class="mt-4 space-y-3">
          <li
            v-for="tuple in inventory.declared_stack_tuples"
            :key="tuple.id"
            class="rounded-lg border border-border p-3 text-sm"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-medium">{{ tuple.name }}</span>
              <code class="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{{ tuple.id }}</code>
              <Badge variant="warning">{{ tupleStatusLabel(tuple.status) }}</Badge>
            </div>
            <p v-if="tuple.pending_reason" class="mt-2 text-xs text-muted-foreground">
              {{ tuple.pending_reason }}
            </p>
          </li>
        </ul>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="components-compatibility-check">
        <CardHeader
          heading-level="h2"
          :title="$t('views.ComponentsView.compatibility_title')"
          :description="$t('views.ComponentsView.compatibility_help')"
        />
        <p
          v-if="allStackTuples.length === 0"
          class="mt-3 text-sm text-muted-foreground"
          data-testid="components-compatibility-no-stacks"
        >
          {{ $t('views.ComponentsView.compatibility_no_stacks') }}
        </p>
        <div v-else>
          <div class="mt-4 flex flex-wrap gap-4">
            <div>
              <label for="components-compatibility-stack-select" class="text-xs font-medium text-muted-foreground">
                {{ $t('views.ComponentsView.compatibility_stack_label') }}
              </label>
              <AppSelect
                v-model="selectedStackTuple"
                input-id="components-compatibility-stack-select"
                :aria-label="$t('views.ComponentsView.compatibility_stack_label')"
                :options="stackOptions"
                option-label="label"
                option-value="value"
                class="mt-1"
                data-testid="components-compatibility-stack-select"
              />
            </div>
            <div>
              <label for="components-compatibility-version-input" class="text-xs font-medium text-muted-foreground">
                {{ $t('views.ComponentsView.compatibility_version_label') }}
              </label>
              <Input
                id="components-compatibility-version-input"
                v-model="selectedStackVersion"
                :aria-label="$t('views.ComponentsView.compatibility_version_label')"
                type="text"
                class="mt-1 block rounded-md border border-border bg-background px-2 py-1 text-sm"
                data-testid="components-compatibility-version-input"
              />
            </div>
          </div>
          <p class="mt-2 text-xs text-muted-foreground" data-testid="components-compatibility-hint">
            {{ $t('views.ComponentsView.compatibility_hint') }}
          </p>
          <p class="mt-1 text-xs text-muted-foreground" data-testid="components-compatibility-basis">
            {{ $t('views.ComponentsView.compatibility_declared_basis') }}
          </p>
          <div class="mt-4 space-y-2" data-testid="components-compatibility-results">
            <p class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.compatibility_results_title') }}</p>
            <p
              v-if="compatibilityLoading"
              class="text-sm text-muted-foreground"
              aria-live="polite"
              data-testid="components-compatibility-loading"
            >
              {{ $t('views.ComponentsView.compatibility_loading') }}
            </p>
            <ErrorAlert
              v-else-if="compatibilityError"
              data-testid="components-compatibility-error"
              :message="$t('views.ComponentsView.compatibility_load_error', { error: compatibilityError })"
              :on-retry="retryCompatibility"
              retry-test-id="components-compatibility-retry"
            />
            <ul v-else-if="compatibilityReport" class="space-y-1 text-sm" aria-live="polite">
              <li
                v-for="result in compatibilityReport.components"
                :key="result.component_id"
                class="flex flex-wrap items-center gap-2"
                data-testid="components-compatibility-result"
              >
                <span class="font-medium" data-testid="components-compatibility-result-name">{{ result.component_name }}</span>
                <Badge :variant="reportResultCompatible(result) ? 'success' : 'warning'" data-testid="components-compatibility-result-status">
                  {{ reportResultCompatible(result) ? $t('views.ComponentsView.compatibility_compatible') : $t('views.ComponentsView.compatibility_incompatible') }}
                </Badge>
                <span v-if="result.reason" class="text-xs text-muted-foreground" data-testid="components-compatibility-result-reason">
                  {{ result.reason }}
                </span>
              </li>
            </ul>
          </div>
        </div>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="components-list">
        <CardHeader
          heading-level="h2"
          :title="$t('views.ComponentsView.components_title')"
          :description="$t('views.ComponentsView.components_help')"
        />
        <ul class="mt-4 space-y-3">
          <li
            v-for="component in inventory.components"
            :key="component.id"
            class="rounded-lg border border-border p-4 text-sm"
            :data-testid="`components-item-${component.id}`"
          >
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="text-base font-medium" data-testid="components-item-name">{{ component.name }}</h3>
              <Badge :variant="component.status === 'present' ? 'success' : 'warning'" data-testid="components-item-status">
                {{ component.status === 'present' ? $t('views.ComponentsView.status_present') : $t('views.ComponentsView.status_pending') }}
              </Badge>
            </div>

            <dl class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <div>
                <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_version') }}</dt>
                <dd class="mt-0.5 break-words font-medium" data-testid="components-item-version">
                  {{ versionText(component) }}
                </dd>
              </div>
              <div>
                <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_digest') }}</dt>
                <dd class="mt-0.5 break-all font-mono text-xs" data-testid="components-item-digest">
                  {{ component.digest ?? $t('views.ComponentsView.digest_not_pinned') }}
                </dd>
              </div>
              <div>
                <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_licence') }}</dt>
                <dd class="mt-0.5 break-words font-medium" data-testid="components-item-licence">
                  <span v-if="safeLicenceLinks(component).length > 0">
                    <span v-for="(link, index) in safeLicenceLinks(component)" :key="`${link.url}-${index}`">
                      <span v-if="index > 0">; </span>
                      <a
                        :href="link.url"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="text-primary-text underline underline-offset-2 hover:no-underline"
                        data-testid="components-item-licence-link"
                        :aria-label="$t('views.ComponentsView.licence_link_aria', { component: component.name, licence: link.licence })"
                      >{{ link.licence }}</a>
                    </span>
                  </span>
                  <span v-else>{{ component.licence }}</span>
                </dd>
              </div>
              <div>
                <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_curatorial_health') }}</dt>
                <dd class="mt-0.5 flex flex-wrap items-center gap-2" data-testid="components-item-curatorial-health">
                  <Badge :variant="curatorialHealthVariant(component.curatorial_health.state)">
                    {{ curatorialHealthLabel(component.curatorial_health.state) }}
                  </Badge>
                  <span v-if="component.curatorial_health.reasons.length > 0" class="text-xs text-muted-foreground">
                    {{ component.curatorial_health.reasons.join('; ') }}
                  </span>
                </dd>
              </div>
            </dl>

            <dl v-if="component.pin_source || component.note || component.pending_reason" class="mt-3 space-y-2 text-xs">
              <div v-if="component.pin_source">
                <dt class="font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_pin_source') }}</dt>
                <dd class="mt-0.5 break-words" data-testid="components-item-pin-source">{{ component.pin_source }}</dd>
              </div>
              <div v-if="component.note">
                <dt class="font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_note') }}</dt>
                <dd class="mt-0.5 break-words">{{ component.note }}</dd>
              </div>
              <div v-if="component.pending_reason">
                <dt class="font-medium text-muted-foreground">{{ $t('views.ComponentsView.field_pending_reason') }}</dt>
                <dd class="mt-0.5 break-words">{{ component.pending_reason }}</dd>
              </div>
            </dl>

            <div class="mt-3" data-testid="components-item-compatibility">
              <p class="text-xs font-medium text-muted-foreground">{{ $t('views.ComponentsView.compatibility_declaration_title') }}</p>
              <ul class="mt-1 space-y-1 text-xs">
                <li
                  v-for="decl in componentCompatibility(component)"
                  :key="decl.stack_tuple"
                  class="flex flex-wrap items-center gap-2"
                  data-testid="components-compatibility-row"
                >
                  <span class="font-medium" data-testid="components-compatibility-stack">{{ decl.stack_name }}</span>
                  <Badge :variant="declarationCompatible(decl) ? 'success' : 'warning'" data-testid="components-compatibility-status">
                    {{ declarationCompatible(decl) ? $t('views.ComponentsView.compatibility_compatible') : $t('views.ComponentsView.compatibility_incompatible') }}
                  </Badge>
                  <span class="text-muted-foreground" data-testid="components-compatibility-stack-status">
                    {{ stackStatusLabel(decl.stack_status) }}
                  </span>
                  <span v-if="declarationVersionText(decl)" class="text-muted-foreground" data-testid="components-compatibility-versions">
                    {{ declarationVersionText(decl) }}
                  </span>
                  <span v-if="decl.reason" class="text-muted-foreground" data-testid="components-compatibility-reason">{{ decl.reason }}</span>
                </li>
              </ul>
            </div>
          </li>
        </ul>
        <p class="mt-4 text-xs text-muted-foreground" data-testid="components-curatorial-health-note">
          {{ inventory.curatorial_health_note }}
        </p>
      </BaseCard>

      <BaseCard as="section" padding="lg" data-testid="components-capability-deltas">
        <CardHeader
          heading-level="h2"
          :title="$t('views.ComponentsView.capability_deltas_title')"
          :description="$t('views.ComponentsView.capability_deltas_help')"
        />
        <p
          v-if="inventory.capability_deltas.length === 0"
          class="mt-3 text-sm text-muted-foreground"
          data-testid="components-capability-deltas-empty"
        >
          {{ $t('views.ComponentsView.capability_deltas_empty') }}
        </p>
        <div v-else class="mt-4 space-y-3">
          <CapabilityDeltaRow
            v-for="(delta, idx) in inventory.capability_deltas"
            :key="capabilityDeltaKey(delta, idx)"
            :delta="delta"
            :sentence="capabilityDeltaSentence(delta)"
            row-testid="components-capability-delta-row"
          />
        </div>
      </BaseCard>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { isCompatibilityReport, isComponentsInventory } from '../lib/componentsInventory'
import { capabilityDeltaKey } from '@/components/runs/capabilityDeltas'
import CapabilityDeltaRow from '@/components/runs/CapabilityDeltaRow.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import PageHeader from '../components/shared/PageHeader.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import BaseCard from '../components/ui/BaseCard.vue'
import CardHeader from '../components/ui/CardHeader.vue'
import Badge from '../components/ui/Badge.vue'
import Input from '../components/ui/Input.vue'
import type { components } from '../lib/api/schema'

type Inventory = components['schemas']['ComponentsInventory']
type ComponentItem = components['schemas']['ComponentRecord']
type ComponentCompatibility = components['schemas']['ComponentCompatibilityRecord']
type StackTupleItem = components['schemas']['StackTupleRecord']
type ComponentCompatibilityReport = components['schemas']['ComponentCompatibilityReport']
type ComponentCapabilityDelta = components['schemas']['ComponentCapabilityDeltaRecord']

const TUPLE_VERSION_KEYS = ['language', 'toolchain', 'package_manager', 'test', 'lint'] as const

const { t } = useI18n()
const inventory = ref<Inventory | null>(null)
const loading = ref(true)
const loadError = ref<string | null>(null)
const selectedStackTuple = ref('')
const selectedStackVersion = ref('')
const compatibilityReport = ref<ComponentCompatibilityReport | null>(null)
const compatibilityLoading = ref(false)
const compatibilityError = ref<string | null>(null)
let compatibilityRequestId = 0

async function load(): Promise<void> {
  loading.value = true
  loadError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/components')
    if (error || !data) {
      inventory.value = null
      loadError.value = formatApiError(error)
      return
    }
    if (!isComponentsInventory(data)) {
      inventory.value = null
      loadError.value = t('views.ComponentsView.invalid_response')
      return
    }
    inventory.value = data
    initializeSelection(data)
    void loadCompatibility()
  } catch (err) {
    inventory.value = null
    loadError.value = formatApiError(err)
  } finally {
    loading.value = false
  }
}

type TupleVersionKey = (typeof TUPLE_VERSION_KEYS)[number]

function tupleVersionLabel(key: TupleVersionKey): string {
  const labels: Record<TupleVersionKey, string> = {
    language: t('views.ComponentsView.version_language'),
    toolchain: t('views.ComponentsView.version_toolchain'),
    package_manager: t('views.ComponentsView.version_package_manager'),
    test: t('views.ComponentsView.version_test'),
    lint: t('views.ComponentsView.version_lint'),
  }
  return labels[key]
}

function stackStatusLabel(status: string): string {
  if (status === 'supported') return t('views.ComponentsView.stack_status_supported')
  if (status === 'planned') return t('views.ComponentsView.stack_status_planned')
  return t('views.ComponentsView.stack_status_not_yet_supported')
}

function tupleStatusLabel(status: string): string {
  return stackStatusLabel(status)
}

function versionText(component: ComponentItem): string {
  if (component.version) return component.version
  if (component.version_source) return t('views.ComponentsView.version_from_source', { source: component.version_source })
  return t('views.ComponentsView.not_recorded')
}

const SAFE_LICENCE_URL = /^https:\/\/[^\s]+$/i

function isSafeLicenceUrl(url: string | null | undefined): boolean {
  const trimmed = (url ?? '').trim()
  if (trimmed.length === 0) return false
  if (trimmed.startsWith('/')) return !trimmed.startsWith('//')
  return SAFE_LICENCE_URL.test(trimmed)
}

function safeLicenceLinks(component: ComponentItem): ComponentItem['licence_links'] {
  return component.licence_links.filter((link) => isSafeLicenceUrl(link.url))
}

function curatorialHealthLabel(state: string): string {
  if (state === 'complete') return t('views.ComponentsView.health_complete')
  if (state === 'needs_attention') return t('views.ComponentsView.health_needs_attention')
  if (state === 'pending') return t('views.ComponentsView.health_pending')
  return t('views.ComponentsView.health_unknown')
}

function curatorialHealthVariant(state: string): 'success' | 'warning' | 'neutral' {
  if (state === 'complete') return 'success'
  if (state === 'needs_attention' || state === 'pending') return 'warning'
  return 'neutral'
}

function plainOr(value: string | null | undefined, fallback: string): string {
  const trimmed = (value ?? '').trim()
  return trimmed.length > 0 ? trimmed : fallback
}

function lowercaseFirst(text: string): string {
  return text.charAt(0).toLowerCase() + text.slice(1)
}

function capabilityDeltaSentence(delta: ComponentCapabilityDelta): string {
  const source = plainOr(delta.source_identity, t('views.ComponentsView.delta_source_unknown'))
  const capability = plainOr(delta.capability, t('views.ComponentsView.delta_capability_unknown'))
  const rawEffect = (delta.effect ?? '').trim()
  let normalizedEffect = rawEffect
  while (normalizedEffect.endsWith('.')) {
    normalizedEffect = normalizedEffect.slice(0, -1)
  }
  const effect = normalizedEffect.length > 0
    ? lowercaseFirst(normalizedEffect)
    : t('views.ComponentsView.delta_effect_unknown')
  if (delta.requirement === 'required') {
    return t('views.ComponentsView.delta_sentence', {
      source,
      requirement: t('views.ComponentsView.delta_requirement_required'),
      capability,
      effect,
    })
  }
  if (delta.requirement === 'optional') {
    return t('views.ComponentsView.delta_sentence', {
      source,
      requirement: t('views.ComponentsView.delta_requirement_optional'),
      capability,
      effect,
    })
  }
  return t('views.ComponentsView.delta_sentence_unknown_requirement', { source, capability, effect })
}

const allStackTuples = computed<StackTupleItem[]>(() => {
  const current = inventory.value
  if (!current) return []
  return [...current.supported_stack_tuples, ...current.declared_stack_tuples]
})

const stackOptions = computed(() =>
  allStackTuples.value.map((tuple) => ({ label: `${tuple.name} (${tuple.id})`, value: tuple.id })),
)

function stackTupleById(id: string): StackTupleItem | undefined {
  return allStackTuples.value.find((tuple) => tuple.id === id)
}

function stackLanguageVersion(tuple: StackTupleItem | undefined): string {
  return (tuple?.versions?.language ?? '').trim()
}

function componentCompatibility(component: ComponentItem): ComponentCompatibility[] {
  return component.compatibility
}

// A declaration is only shown as compatible when it is declared compatible AND
// its stack tuple is actually supported. A compatible declaration for a
// not-yet-supported stack cannot be used, so it must never render a success
// badge.
function declarationCompatible(declaration: ComponentCompatibility): boolean {
  return declaration.compatible === true && declaration.stack_status === 'supported'
}

function reportResultCompatible(result: ComponentCompatibilityReport['components'][number]): boolean {
  return result.compatible === true && compatibilityReport.value?.stack_status === 'supported'
}

function declarationVersionText(declaration: ComponentCompatibility): string {
  const versions = declaration.versions
  if (versions.length === 0) return ''
  return t('views.ComponentsView.compatibility_declaration_versions', { versions: versions.join(', ') })
}

let initializingSelection = false

function initializeSelection(current: Inventory): void {
  initializingSelection = true
  try {
    const initial = current.supported_stack_tuples[0] ?? current.declared_stack_tuples[0]
    selectedStackTuple.value = initial?.id ?? ''
    selectedStackVersion.value = stackLanguageVersion(initial)
  } finally {
    initializingSelection = false
  }
}

watch(
  [selectedStackTuple, selectedStackVersion],
  () => {
    if (initializingSelection || !selectedStackTuple.value) return
    void loadCompatibility()
  },
  { flush: 'sync' },
)

watch(selectedStackTuple, (stackId) => {
  selectedStackVersion.value = stackLanguageVersion(stackTupleById(stackId))
})

function retryCompatibility(): void {
  if (!selectedStackTuple.value) return
  void loadCompatibility()
}

async function loadCompatibility(): Promise<void> {
  const requestId = ++compatibilityRequestId
  compatibilityLoading.value = true
  compatibilityError.value = null
  try {
    const { data, error } = await api.GET('/api/v1/components/compatibility', {
      params: { query: { stack_tuple: selectedStackTuple.value, version: selectedStackVersion.value } },
    })
    if (requestId !== compatibilityRequestId) return
    if (error || !data) {
      compatibilityReport.value = null
      compatibilityError.value = formatApiError(error)
      return
    }
    if (!isCompatibilityReport(data)) {
      compatibilityReport.value = null
      compatibilityError.value = t('views.ComponentsView.compatibility_invalid_response')
      return
    }
    compatibilityReport.value = data
  } catch (err) {
    if (requestId !== compatibilityRequestId) return
    compatibilityReport.value = null
    compatibilityError.value = formatApiError(err)
  } finally {
    if (requestId === compatibilityRequestId) compatibilityLoading.value = false
  }
}

onMounted(load)
</script>
