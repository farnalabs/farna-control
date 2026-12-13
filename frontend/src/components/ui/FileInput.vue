<!--
  FileInput - the one shared native file-selection control.

  A file picker must be a real `<input type="file">` (a text-input wrapper
  cannot carry the `files` FileList), so the design-system guard's `raw_input`
  ratchet has no existing primitive to compose. This is that primitive: a
  thin native input that forwards every attribute (id, `multiple`, `accept`,
  `data-testid`) and listener (`@change`) straight through, so a caller binds
  and tests it exactly as it did the raw element, while the hand-rolled markup
  stops live in a view. It lives in `components/ui`, which the guard exempts by
  construction because a primitive IS the shared surface.

  Caller classes (`class`) and the standard file-input pseudo-element styling
  are both applied to the control.
-->
<template>
  <input
    ref="inputEl"
    :id="id"
    type="file"
    v-bind="$attrs"
    class="block w-full cursor-pointer text-sm file:mr-3 file:cursor-pointer file:rounded-md file:border file:border-border file:bg-secondary/40 file:px-3 file:py-1.5 file:text-sm file:font-medium file:text-foreground hover:file:bg-secondary/60"
  />
</template>

<script setup lang="ts">
import { ref } from 'vue'

defineOptions({ name: 'FileInput', inheritAttrs: false })

defineProps<{ id?: string }>()

const inputEl = ref<HTMLInputElement | null>(null)

defineExpose({ inputEl })
</script>
