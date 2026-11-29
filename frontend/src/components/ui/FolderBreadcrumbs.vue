<!--
  FolderBreadcrumbs - the in-list folder navigation: a clickable root crumb, a
  chevron and the current folder.

  This is deliberately not `components/Breadcrumb.vue`. That primitive derives
  its segments from the route and the build manifest; this one renders in-list
  selection state (a folder picked inside a list view), which has no route of
  its own.

  When `currentLabel` is absent the component renders NOTHING and the caller
  keeps its own section heading (the `h2` fallback each list view already has).
  A heading inside a `<nav>` would announce a landmark that contains no
  navigation, and it would leave the caller with two different owners of the
  same heading.

  The `<nav>` is the root, so a caller's `class` (layout such as `mb-4`) falls
  through onto it; `inheritAttrs: false` keeps every other attribute there too
  rather than leaking onto whichever element happens to render first.

  FAR-2912.
-->
<template>
  <nav
    v-if="currentLabel"
    v-bind="$attrs"
    :aria-label="ariaLabel"
    class="flex items-center gap-2 text-sm"
  >
    <button
      type="button"
      class="text-muted-foreground hover:text-foreground transition-colors"
      :data-testid="rootTestid"
      @click="emit('root-click')"
    >
      {{ rootLabel }}
    </button>
    <ChevronRight :size="12" class="text-muted-foreground" aria-hidden="true" />
    <span class="font-medium text-foreground" aria-current="page">{{ currentLabel }}</span>
  </nav>
</template>

<script setup lang="ts">
import { ChevronRight } from '@lucide/vue'

defineOptions({ name: 'FolderBreadcrumbs', inheritAttrs: false })

withDefaults(defineProps<{
  /** Text of the root crumb button (for example "All pipelines"). */
  rootLabel: string
  /** data-testid for the root button - each caller keeps its existing one. */
  rootTestid: string
  /** The selected folder. Absent -> the component renders nothing. */
  currentLabel?: string
  /** Accessible name of the nav landmark. */
  ariaLabel?: string
}>(), {
  ariaLabel: 'Breadcrumb',
})

const emit = defineEmits<{ 'root-click': [] }>()
</script>
