<template>
  <!--
    FAR-2973: one model backend per review tier.

    Entry 2 reviews a change at three risk levels (light, standard, deep) and
    cannot pin a customer's model backend itself, because the library entry is
    shared across organisations. The operator binds one of THEIR OWN backends to
    each tier here, and the binding is stored on the install record.

    The warning region is announced, so a tier left unbound is not a silent
    state: an aria-live region is announced when content changes inside an
    element that was ALREADY on the page, so the container mounts
    unconditionally and stays empty until a tier is unbound (the same rule
    CollectionDetailView follows for its install warnings).
  -->
  <div class="space-y-4">
    <p class="text-sm text-muted-foreground" data-testid="tier-backend-mapping">
      {{ $t('components.TierBackendMappingFields.intro') }}
    </p>

    <div
      v-if="backends.length === 0"
      class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning-text"
      data-testid="tier-backend-mapping-no-backends"
    >
      <p class="font-medium">{{ $t('components.TierBackendMappingFields.no_backends_title') }}</p>
      <p class="mt-1">{{ $t('components.TierBackendMappingFields.no_backends_body') }}</p>
      <router-link
        to="/admin/model-backends"
        class="mt-2 inline-block font-medium underline"
        data-testid="tier-backend-mapping-add-backend"
      >
        {{ $t('components.TierBackendMappingFields.add_backend') }}
      </router-link>
    </div>

    <div class="space-y-1">
      <label for="tier-backend-mapping-light" class="block text-sm font-medium text-foreground">
        {{ $t('components.TierBackendMappingFields.tier_light') }}
        <span class="block text-xs font-normal text-muted-foreground">
          {{ $t('components.TierBackendMappingFields.role_light') }}
        </span>
      </label>
      <AppSelect
        id="tier-backend-mapping-light"
        :model-value="modelValue.light ?? ''"
        :options="options"
        option-label="label"
        option-value="value"
        :placeholder="$t('components.TierBackendMappingFields.select_backend')"
        :disabled="disabled"
        data-testid="tier-backend-mapping-light"
        @update:model-value="setTier('light', $event)"
      />
    </div>

    <div class="space-y-1">
      <label for="tier-backend-mapping-standard" class="block text-sm font-medium text-foreground">
        {{ $t('components.TierBackendMappingFields.tier_standard') }}
        <span class="block text-xs font-normal text-muted-foreground">
          {{ $t('components.TierBackendMappingFields.role_standard') }}
        </span>
      </label>
      <AppSelect
        id="tier-backend-mapping-standard"
        :model-value="modelValue.standard ?? ''"
        :options="options"
        option-label="label"
        option-value="value"
        :placeholder="$t('components.TierBackendMappingFields.select_backend')"
        :disabled="disabled"
        data-testid="tier-backend-mapping-standard"
        @update:model-value="setTier('standard', $event)"
      />
    </div>

    <div class="space-y-1">
      <label for="tier-backend-mapping-deep" class="block text-sm font-medium text-foreground">
        {{ $t('components.TierBackendMappingFields.tier_deep') }}
        <span class="block text-xs font-normal text-muted-foreground">
          {{ $t('components.TierBackendMappingFields.role_deep') }}
        </span>
      </label>
      <AppSelect
        id="tier-backend-mapping-deep"
        :model-value="modelValue.deep ?? ''"
        :options="options"
        option-label="label"
        option-value="value"
        :placeholder="$t('components.TierBackendMappingFields.select_backend')"
        :disabled="disabled"
        data-testid="tier-backend-mapping-deep"
        @update:model-value="setTier('deep', $event)"
      />
    </div>

    <div aria-live="polite" class="empty:sr-only" data-testid="tier-backend-mapping-unbound-live">
      <p
        v-if="unbound.length > 0"
        class="rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning-text"
        data-testid="tier-backend-mapping-unbound"
      >
        {{ $t('components.TierBackendMappingFields.unbound_warning', { tiers: unboundLabels }) }}
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import {
  type ReviewTier,
  type TierBackendMapping,
  unboundReviewTiers,
} from '../../lib/reviewTiers'

interface TierBackendOption {
  id: string
  name: string
  display_name?: string | null
}

const props = withDefaults(defineProps<{
  /** The current binding, keyed by review tier. A missing tier is unbound. */
  modelValue: TierBackendMapping
  /** The organisation's own model backends (never the entry's). */
  backends: TierBackendOption[]
  disabled?: boolean
}>(), { disabled: false })

const emit = defineEmits<{
  'update:modelValue': [TierBackendMapping]
}>()

const { t } = useI18n()

const options = computed(() =>
  props.backends.map((backend) => {
    const label = backend.display_name?.trim() || backend.name
    // Show the organisation's own label AND the backend name when they differ,
    // so two similarly named backends stay distinguishable.
    const suffix = backend.display_name?.trim() ? ` (${backend.name})` : ''
    return { value: backend.id, label: `${label}${suffix}` }
  }),
)

const unbound = computed(() => unboundReviewTiers(props.modelValue))

const unboundLabels = computed(() =>
  unbound.value.map((tier) => t(`components.TierBackendMappingFields.tier_${tier}`)).join(', '),
)

/**
 * Emit the WHOLE mapping with the changed tier set, so a parent that stores it
 * verbatim always holds the operator's complete desired binding.
 *
 * Clearing a tier DELETES the key rather than storing an empty string: an empty
 * id would be indistinguishable from a real binding to anything that only
 * checks presence, and the install payload is read by
 * ``build_install_tier_backend_mapping`` which counts a present-but-blank id as
 * a supplied value and refuses it.
 */
function setTier(tier: ReviewTier, value: unknown): void {
  // AppSelect forwards the raw select value, which the wrapper types as
  // unknown; a backend id is always a string, so anything else is treated as a
  // cleared selection rather than being stored.
  const backendId = typeof value === 'string' ? value : ''
  const next: TierBackendMapping = { ...props.modelValue }
  if (backendId) {
    next[tier] = backendId
  } else {
    delete next[tier]
  }
  emit('update:modelValue', next)
}
</script>
