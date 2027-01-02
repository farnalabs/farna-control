<template>
  <div v-if="rows.length > 0">
    <!-- Run-level block: pointers to the trace the agent harness
         wrote to the customer's Langfuse. Farna links out; it never reads or
         stores the trace, so every state below says only what was observed. -->
    <section
      v-if="!inline"
      data-testid="run-detail-trace-ref"
      class="rounded-lg border border-border bg-card p-4"
    >
      <h2 class="text-sm font-semibold text-foreground">{{ $t('views.RunDetailView.agent_trace_title') }}</h2>
      <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.RunDetailView.agent_trace_help') }}</p>
      <ul class="mt-3 space-y-3">
        <li
          v-for="row in rows"
          :key="row.key"
          data-testid="run-detail-trace-ref-row"
          class="space-y-1"
        >
          <p class="text-xs font-medium text-foreground">
            <span class="select-all">{{ row.ref.node_id }}</span>
            <span class="ml-2 font-normal text-muted-foreground">{{ $t('views.RunDetailView.agent_trace_attempt_label', { attempt: row.ref.attempt }) }}</span>
          </p>
          <p v-if="row.statusKey" class="text-xs text-muted-foreground">{{ $t(row.statusKey) }}</p>
          <p v-if="row.isConfirmed" class="text-xs text-muted-foreground">
            {{ $t('views.RunDetailView.agent_trace_confirmed') }}
            <time v-if="row.confirmedText" :datetime="row.confirmedAt">{{ row.confirmedText }}</time>
          </p>
          <a
            v-if="row.openHref"
            :href="row.openHref"
            target="_blank"
            rel="noopener noreferrer"
            data-testid="run-detail-trace-ref-open"
            :aria-label="$t('views.RunDetailView.agent_trace_open_aria', { host: row.ref.host })"
            class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-primary-text hover:bg-primary/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {{ $t('views.RunDetailView.agent_trace_open') }}
            <span class="font-mono">{{ row.ref.host }}</span>
          </a>
          <p v-if="row.noteKey" class="text-xs text-muted-foreground">{{ $t(row.noteKey) }}</p>
          <div class="flex flex-wrap items-center gap-2">
            <code class="select-all rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{{ row.ref.run_tag }}</code>
            <Button
              variant="ghost"
              size="sm"
              data-testid="run-detail-trace-ref-copy-tag"
              class="gap-1"
              :aria-label="$t('views.RunDetailView.agent_trace_copy_tag_aria', { tag: row.ref.run_tag, node: row.ref.node_id, attempt: row.ref.attempt })"
              @click="copyTag(row.ref.run_tag)"
            >
              <Copy aria-hidden="true" class="h-3 w-3" />
              {{ $t('views.RunDetailView.agent_trace_copy_tag') }}
            </Button>
          </div>
        </li>
      </ul>
      <output
        aria-live="polite"
        data-testid="run-detail-trace-ref-copy-status"
        class="empty:sr-only mt-2 block text-xs"
        :class="copyFailed ? 'text-destructive-text' : 'text-success-text'"
      >{{ copyMessage }}</output>
    </section>

    <!-- Per-node reference: the node attempt's pointer rendered in
         the execution-trace row, never collapsed into one run-level link. -->
    <div v-else>
      <div class="mt-1 space-y-1">
        <div
          v-for="row in rows"
          :key="row.key"
          data-testid="run-detail-node-trace-ref"
          class="flex flex-wrap items-center gap-1.5 text-xs"
        >
          <span class="text-muted-foreground">{{ $t('views.RunDetailView.agent_trace_attempt_label', { attempt: row.ref.attempt }) }}</span>
          <span v-if="row.statusKey" class="text-muted-foreground">{{ $t(row.statusKey) }}</span>
          <span v-if="row.isConfirmed" class="text-muted-foreground">
            {{ $t('views.RunDetailView.agent_trace_confirmed') }}
            <time v-if="row.confirmedText" :datetime="row.confirmedAt">{{ row.confirmedText }}</time>
          </span>
          <a
            v-if="row.openHref"
            :href="row.openHref"
            target="_blank"
            rel="noopener noreferrer"
            data-testid="run-detail-trace-ref-open"
            :aria-label="$t('views.RunDetailView.agent_trace_open_aria', { host: row.ref.host })"
            class="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-xs font-medium text-primary-text hover:bg-primary/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {{ $t('views.RunDetailView.agent_trace_open') }}
            <span class="font-mono">{{ row.ref.host }}</span>
          </a>
          <span v-if="row.noteKey" class="text-muted-foreground">{{ $t(row.noteKey) }}</span>
          <code class="select-all rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{{ row.ref.node_tag }}</code>
          <Button
            variant="ghost"
            size="sm"
            data-testid="run-detail-node-trace-ref-copy-tag"
            class="gap-1"
            :aria-label="$t('views.RunDetailView.agent_trace_copy_tag_aria', { tag: row.ref.node_tag, node: row.ref.node_id, attempt: row.ref.attempt })"
            @click="copyTag(row.ref.node_tag)"
          >
            <Copy aria-hidden="true" class="h-3 w-3" />
            {{ $t('views.RunDetailView.agent_trace_copy_tag') }}
          </Button>
        </div>
      </div>
      <output
        aria-live="polite"
        data-testid="run-detail-node-trace-ref-copy-status"
        class="empty:sr-only mt-1 block text-xs"
        :class="copyFailed ? 'text-destructive-text' : 'text-success-text'"
      >{{ copyMessage }}</output>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Copy } from '@lucide/vue'
import Button from '@/components/ui/Button.vue'
import { safeExternalUrl } from '@/lib/safeUrl'
import { formatDateShortWithTime, toDate } from '@/lib/formatDate'
import { isTerminalStatus } from '@/constants/runStatuses'
import type { components } from '@/lib/api/client'

type TraceRef = components['schemas']['TraceRefResponse']

const props = defineProps<{
  traceRefs?: TraceRef[] | null
  runStatus: string
  /** When set, render only refs for this node as compact inline rows. */
  nodeId?: string | null
}>()

const { t } = useI18n()

const inline = computed<boolean>(() => typeof props.nodeId === 'string')
const terminal = computed<boolean>(() => isTerminalStatus(props.runStatus))

interface DisplayRow {
  key: string
  ref: TraceRef
  openHref: string | null
  statusKey: string | null
  noteKey: string | null
  isConfirmed: boolean
  confirmedAt: string
  confirmedText: string
}

function hasTarget(ref: TraceRef): boolean {
  return Boolean(ref.host) && Boolean(ref.project_id)
}

/** The safe outbound destination for one ref, or null when none can be built. */
function safeLink(ref: TraceRef): string | null {
  if (!hasTarget(ref)) return null
  return safeExternalUrl(ref.link)
}

/**
 * A link is only ever offered for a session-seen or confirmed ref, and only
 * when both the snapshotted host/project exist and the URL passes the scheme
 * guard. Every other state stays tag-only rather than rendering a dead anchor.
 */
function linkHref(ref: TraceRef): string | null {
  if (ref.status !== 'session_seen' && ref.status !== 'confirmed') return null
  return safeLink(ref)
}

function noLinkNoteKey(ref: TraceRef): string {
  return hasTarget(ref)
    ? 'views.RunDetailView.agent_trace_search_by_tag'
    : 'views.RunDetailView.agent_trace_no_target'
}

function confirmedDisplay(confirmedAt: string | null | undefined): { at: string; text: string } {
  if (!confirmedAt) return { at: '', text: '' }
  if (!toDate(confirmedAt)) return { at: '', text: '' }
  return { at: confirmedAt, text: formatDateShortWithTime(confirmedAt) }
}

function describeStatus(ref: TraceRef, isTerminal: boolean): Pick<DisplayRow, 'statusKey' | 'noteKey' | 'isConfirmed' | 'confirmedAt' | 'confirmedText'> {
  const openHref = linkHref(ref)
  if (ref.status === 'configured') {
    return {
      statusKey: isTerminal
        ? 'views.RunDetailView.agent_trace_configured_terminal'
        : 'views.RunDetailView.agent_trace_configured_live',
      noteKey: null,
      isConfirmed: false,
      confirmedAt: '',
      confirmedText: '',
    }
  }
  if (ref.status === 'session_seen') {
    return {
      statusKey: 'views.RunDetailView.agent_trace_session_seen',
      noteKey: openHref === null ? noLinkNoteKey(ref) : null,
      isConfirmed: false,
      confirmedAt: '',
      confirmedText: '',
    }
  }
  if (ref.status === 'confirmed') {
    const confirmed = confirmedDisplay(ref.confirmed_at)
    return {
      statusKey: null,
      noteKey: openHref === null ? noLinkNoteKey(ref) : null,
      isConfirmed: true,
      confirmedAt: confirmed.at,
      confirmedText: confirmed.text,
    }
  }
  // absent, unverifiable, stale, pending and any unknown status: keep the tag
  // and ask the user to search for it, never a dead link.
  return { statusKey: null, noteKey: noLinkNoteKey(ref), isConfirmed: false, confirmedAt: '', confirmedText: '' }
}

const rows = computed<DisplayRow[]>(() => {
  const source = Array.isArray(props.traceRefs) ? props.traceRefs : []
  const visible = inline.value
    ? source.filter((ref) => ref.node_id === props.nodeId)
    : source
  return visible.map((ref) => ({
    key: `${ref.provider}:${ref.node_id}:${ref.attempt}`,
    ref,
    openHref: linkHref(ref),
    ...describeStatus(ref, terminal.value),
  }))
})

const copyMessage = ref('')
const copyFailed = ref(false)

async function copyTag(tag: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(tag)
    copyMessage.value = t('views.RunDetailView.agent_trace_copied_tag', { tag })
    copyFailed.value = false
  } catch {
    copyMessage.value = t('views.RunDetailView.agent_trace_copy_failed')
    copyFailed.value = true
  }
}
</script>
