<template>
  <Dialog
    v-model:visible="visible"
    :modal="modal"
    :draggable="draggable"
    v-bind="$attrs"
  >
    <template v-if="$slots.header" #header>
      <slot name="header" />
    </template>
    <slot />
    <template v-if="$slots.footer" #footer>
      <slot name="footer" />
    </template>
  </Dialog>
</template>

<script setup lang="ts">
import Dialog from 'primevue/dialog'

defineOptions({ inheritAttrs: false })

withDefaults(defineProps<{
  modal?: boolean
  draggable?: boolean
}>(), {
  modal: true,
  draggable: false,
})

const visible = defineModel<boolean>('visible', { default: false })
</script>
