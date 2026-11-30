<template>
  <div :class="rootClass" role="alert" aria-live="assertive">
    <div class="min-w-0">
      <slot v-if="$slots.default" />
      <p v-else-if="isProblem">{{ problem!.title }}: {{ problem!.detail }}</p>
      <p v-else-if="message">{{ message }}</p>
      <button type="button"
        v-if="onRetry && retryable !== false"
        class="ml-2 underline"
        :data-testid="retryTestId"
        @click="onRetry"
      >
        {{ $t('components.ErrorAlert.retry') }}
      </button>
      <div v-if="$slots.actions" class="mt-2 flex flex-wrap items-center gap-2">
        <slot name="actions" />
      </div>
    </div>
    <button
      v-if="onDismiss && dismissLabel && dismissIcon"
      type="button"
      class="shrink-0 -m-1.5 p-1.5"
      :aria-label="dismissLabel"
      data-testid="error-alert-dismiss"
      @click="onDismiss"
    >
      <X :size="16" aria-hidden="true" />
    </button>
    <button
      v-else-if="onDismiss && dismissLabel"
      type="button"
      class="ml-2 underline"
      data-testid="error-alert-dismiss"
      @click="onDismiss"
    >
      {{ dismissLabel }}
    </button>
  </div>
</template>

<script setup lang="ts">
/*
 * The ONE shared error surface.
 *
 * The root carries `role="alert"`: an error appears as the result of a failed
 * request, which is a dynamic change — without a live role the message is
 * rendered but never announced. Call sites that already pass `role="alert"`
 * (FolderListError, the pipeline move banner) keep working unchanged, and a
 * caller-supplied role still wins via attribute fallthrough.
 *
 * There is exactly ONE live region (this root). A caller that passes body
 * content through the default slot — a validation-error list, a bespoke
 * message shape — must not add a second `role="alert"`/`aria-live` inside it:
 * the body is part of this root's announcement.
 *
 * Slots:
 * - default: replaces the message text (a `ProblemDetail` or `message` string)
 *   when supplied; the retry/dismiss controls stay available.
 * - actions: extra controls beneath the body (e.g. a retry button for surfaces
 *   that do not use the inline `onRetry` affordance).
 */
import { computed } from 'vue'
import { X } from '@lucide/vue'
import { isProblemDetail, type ProblemDetail } from '../../lib/api/formatError'

const props = withDefaults(defineProps<{
  message?: string | ProblemDetail | null
  onRetry?: () => void
  retryable?: boolean
  retryTestId?: string
  onDismiss?: () => void
  dismissLabel?: string
  compact?: boolean
  dismissIcon?: boolean
}>(), { retryable: true, compact: false, dismissIcon: false, retryTestId: 'error-alert-retry' })

const isProblem = computed(() => props.message && isProblemDetail(props.message))
const problem = computed(() => isProblem.value ? props.message as ProblemDetail : null)

// compact: the tighter density used inside dense forms/dialogs (p-3 text-sm),
// matching the bespoke boxes this component replaced. dismissIcon: lays the
// root out as a flex row so the icon-only dismiss sits right of the message.
const rootClass = computed(() => [
  'rounded-lg border border-destructive/50 bg-destructive/10 text-destructive-text',
  props.compact ? 'p-3 text-sm' : 'p-4',
  props.dismissIcon ? 'flex items-start justify-between' : '',
].filter(Boolean).join(' '))
</script>
