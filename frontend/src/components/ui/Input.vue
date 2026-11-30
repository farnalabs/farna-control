<template>
  <InputText
    v-bind="attrs"
    :class="[attrs.class, variantClass]"
    :id="resolvedId"
    :model-value="textValue"
    :type="type"
    :placeholder="placeholder"
    :disabled="disabled"
    :invalid="invalid"
    :autocomplete="resolvedAutocomplete"
    :inputmode="inputmode"
    :min="min"
    :max="max"
    :step="step"
    :required="resolvedNativeRequired"
    :aria-required="resolvedAriaRequired"
    :aria-describedby="resolvedDescribedBy"
    :aria-invalid="resolvedAriaInvalid"
    @update:model-value="onUpdate"
  />
</template>

<script setup lang="ts">
import InputText from 'primevue/inputtext'
import { computed } from 'vue'
import { resolveAutocomplete, useFieldControl } from '../../composables/useFieldControl'

/*
 * Two shapes (FAR-2909):
 *   - `default` - the plain InputText wrapper: PrimeVue's own field styling.
 *   - `auth`    - the pre-auth login fields' treatment: a box-shadow/border-
 *     colour transition and a `:focus-visible` ring, carried over from the
 *     `.input-teal` rule `style.css` used to hold before it was deleted. It is
 *     painted from this SFC's scoped style block, NOT a utility class, for the
 *     same reason `Button`'s app-token variants are: a `@layer components` rule
 *     (which is what the deleted `.input-teal` was) loses to PrimeVue's
 *     `@layer primevue` component CSS, so the focus border and shadow have to
 *     win on specificity as well as layer. The scoped rules
 *     (`.p-inputtext.ui-input-auth`, plus the scope attribute Vue adds) outrank
 *     `.p-inputtext:enabled:focus`.
 *
 * Callers keep their layout utilities (`w-full px-3 py-2 text-sm`);
 * `variant` only owns the focus treatment.
 */
defineOptions({ inheritAttrs: false })

type InputVariant = 'default' | 'auth'

const props = withDefaults(defineProps<{
  modelValue?: string | number | null
  modelModifiers?: { number?: boolean }
  type?: string
  placeholder?: string
  disabled?: boolean
  invalid?: boolean
  autocomplete?: boolean | string
  inputmode?: 'none' | 'text' | 'search' | 'url' | 'email' | 'tel' | 'numeric' | 'decimal'
  min?: string | number
  max?: string | number
  step?: string | number
  variant?: InputVariant
}>(), {
  variant: 'default',
})

/**
 * The class that selects the scoped auth rules. `undefined` for `default`, so
 * the rendered class attribute is exactly what the caller passed.
 */
const variantClass = computed(() => (props.variant === 'auth' ? 'ui-input-auth' : undefined))

const emit = defineEmits<{
  (e: 'update:modelValue', value: string | number | null): void
}>()

const {
  attrs,
  textValue,
  resolvedId,
  resolvedDescribedBy,
  resolvedAriaInvalid,
  resolvedAriaRequired,
  resolvedNativeRequired,
} = useFieldControl(() => props.modelValue)

const resolvedAutocomplete = computed(() => resolveAutocomplete(props.autocomplete))

// A native `<input type="number">` with `v-model` casts its value to a number
// (Vue's own v-model behaviour), and `v-model.number` does so explicitly. Match
// both so replacing a raw input with this wrapper cannot change the emitted
// type.
//
// PrimeVue emits `string | undefined` when the field is cleared; the default
// parameter is that same empty-string fallback, so no separate `next` alias (and
// no literal-fallback reassignment) is needed.
function onUpdate(value: string = '') {
  const numeric = props.modelModifiers?.number || props.type === 'number'
  if (numeric && value !== '') {
    emit('update:modelValue', Number(value))
    return
  }
  emit('update:modelValue', value)
}
</script>

<style scoped>
/*
 * `variant="auth"` - the login fields' focus treatment, carried over from the
 * `.input-teal` rule `style.css` no longer holds (same transition, border
 * colour and 1px ring). Two classes beat PrimeVue's
 * `.p-inputtext:enabled:focus`; the scoped attribute adds another step.
 * PrimeVue emits its CSS inside `@layer primevue` (FAR-2817), while an SFC
 * style block is unlayered, so this also wins on layer where both declare the
 * same property.
 */
.p-inputtext.ui-input-auth {
  transition: box-shadow 200ms var(--ease-out), border-color 200ms var(--ease-out);
}

.p-inputtext.ui-input-auth:focus-visible {
  /*
   * The app's global focus outline (`@layer base`). PrimeVue's own
   * `.p-inputtext:enabled:focus` would replace it with its tokenised ring, so
   * the auth variant restates it to keep the focus state the login fields had
   * before adoption: the app outline plus the 1px teal shadow below.
   */
  outline: 2px solid hsla(var(--ring) / 0.8);
  outline-offset: 2px;
  border-color: hsla(var(--ring) / 0.6);
  box-shadow: 0 0 0 1px hsla(var(--ring) / 0.3);
}
</style>
