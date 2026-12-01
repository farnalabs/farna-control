<template>
  <button
    ref="itemRef"
    v-bind="attrs"
    type="button"
    role="menuitem"
    tabindex="-1"
    :disabled="disabled"
    :aria-disabled="disabled ? 'true' : undefined"
    @click="onClick"
    @keydown="onKeydown"
  >
    <slot />
  </button>
</template>

<script setup lang="ts">
/**
 * A row in a `MenuButton` panel (FAR-2913): `role="menuitem"` with
 * `tabindex="-1"` so the menu's roving focus owns it, plus a real disabled
 * state. Enter and Space activate it exactly like a click, and the native
 * button's own click is suppressed on those keys so a keyboard activation
 * cannot fire twice.
 *
 * Every other attribute (`data-testid`, `aria-*`, listeners, `class`) lands on
 * the button, so a site keeps the styling and test hooks it had before.
 */
import { ref, useAttrs } from 'vue'

defineOptions({ name: 'UiMenuItem', inheritAttrs: false })

const props = withDefaults(defineProps<{
  disabled?: boolean
}>(), { disabled: false })

const emit = defineEmits<{ (e: 'click', event: MouseEvent | KeyboardEvent): void }>()

const attrs = useAttrs()
const itemRef = ref<HTMLButtonElement | null>(null)

function activate(event: MouseEvent | KeyboardEvent): void {
  if (props.disabled) return
  emit('click', event)
}

function onClick(event: MouseEvent): void {
  activate(event)
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key !== 'Enter' && event.key !== ' ') return
  // Prevent the browser's synthetic click so the emit above is the only one.
  event.preventDefault()
  activate(event)
}

defineExpose({ focus: () => itemRef.value?.focus() })
</script>
