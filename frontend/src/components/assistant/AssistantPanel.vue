<template>
  <div
    v-if="store.panelState !== 'closed'"
    class="assistant-panel"
    :class="panelClasses"
    :style="panelStyle"
  >
    <!-- eslint-disable-next-line vuejs-accessibility/no-static-element-interactions -- the titlebar is keyboard-accessible via the arrow-key handlers -->
    <div
      class="assistant-titlebar"
      @mousedown="startDrag"
      @keydown.up="handleTitlebarArrowKey($event, 0, -1)"
      @keydown.down="handleTitlebarArrowKey($event, 0, 1)"
      @keydown.left="handleTitlebarArrowKey($event, -1, 0)"
      @keydown.right="handleTitlebarArrowKey($event, 1, 0)"
    >
      <div class="flex items-center gap-2 flex-1 min-w-0">
        <template v-if="editingName && store.activeSession">
          <Input
            id="assistantpanel-name-input"
            :ref="setNameInputRef"
            v-model="editNameValue"
            :aria-label="$t('components.assistant.AssistantPanel.session_label')"
            class="assistant-name-input text-sm font-semibold"
            @keydown.enter="saveName"
            @keydown.escape="cancelEditName"
            @blur="saveName"
            @mousedown.stop
            @click.stop
          />
        </template>
        <template v-else>
          <button type="button"
            class="text-sm font-semibold truncate hover:opacity-80 bg-transparent border-0 p-0 text-left"
            :title="$t('components.assistant.AssistantPanel.click_to_rename')"
            @click.stop="startEditName"
            @dblclick.stop="startEditName"
          >
            <template v-if="store.activeSession && store.activeSession.name">
              {{ store.activeSession.name }}
            </template>
            <template v-else-if="store.activeSession">
              {{ $t('components.assistant.AssistantPanel.session_label') }} {{ store.activeSession.session_number ? '#' + store.activeSession.session_number : shortId(store.activeSession.id) }}
            </template>
            <template v-else>{{ $t('components.assistant.AssistantPanel.assistant') }}</template>
          </button>
        </template>
        <span v-if="store.isStreaming" class="assistant-pulse-dot" />
      </div>
      <div class="flex items-center gap-1">
        <Button
          v-if="store.activeSessionId && store.messages.length > 0"
          type="button"
          variant="secondary-text"
          size="xs"
          @click="exportTranscript"
          title="Export Transcript"
          :aria-label="$t('components.assistant.export_transcript')"
          data-testid="assistant-tabbar-export"
        >
          <template #icon>
            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
              <polyline points="7 10 12 15 17 10" />
              <line x1="12" y1="15" x2="12" y2="3" />
            </svg>
          </template>
        </Button>

        <Button
          v-if="store.panelState === 'floating'"
          type="button"
          variant="secondary-text"
          size="xs"
          @click="store.setPanelState('docked')"
          title="Dock"
          :aria-label="$t('components.assistant.dock_panel')"
          data-testid="assistant-tabbar-dock"
        >
          <template #icon>
            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <rect x="3" y="3" width="18" height="18" rx="2" />
              <line x1="9" y1="3" x2="9" y2="21" />
            </svg>
          </template>
        </Button>
        <Button
          v-if="store.panelState === 'docked'"
          type="button"
          variant="secondary-text"
          size="xs"
          @click="store.setPanelState('floating')"
          title="Undock"
          :aria-label="$t('components.assistant.undock_panel')"
          data-testid="assistant-tabbar-undock"
        >
          <template #icon>
            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <rect x="3" y="3" width="18" height="18" rx="2" />
              <path d="M15 3l6 0 0 6" />
              <path d="M21 3l-9 9" />
            </svg>
          </template>
        </Button>

        <Button
          v-if="store.panelState !== 'maximised'"
          type="button"
          variant="secondary-text"
          size="xs"
          @click="store.setPanelState('maximised')"
          title="Maximise"
          :aria-label="$t('components.assistant.maximise')"
          data-testid="assistant-tabbar-maximise"
        >
          <template #icon>
            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <rect x="3" y="3" width="18" height="18" rx="2" />
            </svg>
          </template>
        </Button>
        <Button
          v-else
          type="button"
          variant="secondary-text"
          size="xs"
          @click="store.setPanelState('docked')"
          title="Minimise"
          :aria-label="$t('components.assistant.minimise')"
          data-testid="assistant-tabbar-minimise"
        >
          <template #icon>
            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <rect x="3" y="3" width="18" height="18" rx="2" />
              <line x1="3" y1="12" x2="21" y2="12" />
            </svg>
          </template>
        </Button>
        <Button
          type="button"
          variant="secondary-text"
          size="xs"
          @click="store.setPanelState('closed')"
          title="Close"
          :aria-label="$t('components.assistant.close_panel')"
          data-testid="assistant-tabbar-close"
        >
          <template #icon>
            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true" focusable="false">
              <line x1="18" y1="6" x2="6" y2="18" />
              <line x1="6" y1="6" x2="18" y2="18" />
            </svg>
          </template>
        </Button>
      </div>
    </div>

    <div
      v-if="store.error"
      class="flex items-center justify-between px-3 py-2 text-sm border-b"
      :class="isRateLimitError ? 'text-warning-text bg-warning/10 border-warning/20' : 'text-destructive-text bg-destructive/5'"
    >
      <span>{{ store.error }}</span>
      <button type="button"
        class="shrink-0 ml-2 hover:opacity-80"
        :class="isRateLimitError ? 'text-warning-text' : 'text-destructive-text'"
        @click="store.error = null"
        :aria-label="$t('components.assistant.dismiss_error')"
      >
        &times;
      </button>
    </div>
    <div class="assistant-body">
      <div class="assistant-sidebar" :class="{ open: showSidebar }">
        <AssistantSessionDrawer
          @close="showSidebar = false"
          @select-session="showSidebar = false"
        />
      </div>
      <div class="assistant-main">
          <StateTabs
            v-model="activeTab"
            class="assistant-chat-tabs"
            :tabs="assistantTabs"
            :ariaLabel="$t('components.assistant.AssistantPanel.assistant')"
            id-prefix="assistant-tab"
            testid-prefix="assistant-tab"
            panel-id-prefix="assistant-tab-panel"
            list-class="flex items-center border-b px-2"
            tab-class="px-3 py-2 text-xs font-medium transition-colors motion-reduce:transition-none border-b-2"
            active-class="text-primary-text border-primary"
            inactive-class="border-transparent text-muted-foreground hover:text-foreground"
          />
          <AssistantChat
            v-show="activeTab === 'chat'"
            id="assistant-tab-panel-chat"
            ref="chatRef"
            role="tabpanel"
            aria-labelledby="assistant-tab-chat"
          />
          <AssistantSkillManager
            v-if="activeTab === 'skills'"
            id="assistant-tab-panel-skills"
            role="tabpanel"
            aria-labelledby="assistant-tab-skills"
          />
          <div
            v-show="activeTab === 'sessions'"
            id="assistant-tab-panel-sessions"
            class="flex-1 overflow-auto p-2"
            role="tabpanel"
            aria-labelledby="assistant-tab-sessions"
          >
            <AssistantSessionDrawer @select-session="activeTab = 'chat'" />
          </div>
          <AssistantContextSources
            v-show="activeTab === 'sources'"
            id="assistant-tab-panel-sources"
            role="tabpanel"
            aria-labelledby="assistant-tab-sources"
          />
      </div>
    </div>

    <div
      v-if="store.panelState === 'floating' || store.panelState === 'docked'"
      class="assistant-resize-handle"
      aria-hidden="true"
      @mousedown="startResize"
    />
  </div>

  <button type="button"
    v-else
    class="assistant-floating-btn"
    @click="store.setPanelState('floating')"
    title="Open Assistant"
    :aria-label="$t('components.assistant.open_assistant')"
  >
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="2"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
    </svg>
  </button>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onUnmounted } from "vue";
import { shortId } from "@/utils/format";
import { useAssistantStore } from "@/composables/useAssistantStore";
import { useAssistantContext } from "@/composables/useAssistantContext";
import Input from "../ui/Input.vue";
import Button from "../ui/Button.vue";
import StateTabs from "../shared/StateTabs.vue";
import type { StateTab } from "../shared/StateTabs.vue";
import AssistantChat from "./AssistantChat.vue";
import AssistantSessionDrawer from "./AssistantSessionDrawer.vue";
import AssistantSkillManager from "./AssistantSkillManager.vue";
import AssistantContextSources from "./AssistantContextSources.vue";

const store = useAssistantStore();
const { pageContext } = useAssistantContext();
watch(
  pageContext,
  (ctx) => {
    store.setPageContext({ ...ctx, entities: [...ctx.entities] });
  },
  { immediate: true },
);
const showSidebar = ref(false);
// The strip is a StateTabs instance: it owns the tablist semantics, the roving
// tabindex and the arrow-key pattern, while `list-class`/`tab-class`/
// `active-class` keep this panel's own flush, border-bottom treatment (the
// scoped `.assistant-tab` rules cannot reach StateTabs' inner buttons).
const assistantTabs: StateTab[] = [
  { id: "chat", label: "Chat" },
  { id: "skills", label: "Skills" },
  { id: "sessions", label: "Sessions" },
  { id: "sources", label: "Sources" },
];
const activeTab = ref<string>("chat");

const editingName = ref(false)
const editNameValue = ref('')
const nameInputRef = ref<HTMLInputElement | null>(null)

// `Input` renders a PrimeVue InputText, so a template ref resolves to the
// component instance; keep the native element for the imperative focus/select.
function setNameInputRef(el: unknown): void {
  const root = (el as { $el?: unknown } | null)?.$el
  nameInputRef.value = (root ?? el) as HTMLInputElement | null
}

function startEditName() {
  if (!store.activeSession) return
  editNameValue.value = store.activeSession.name || ''
  editingName.value = true
  nextTick(() => {
    nameInputRef.value?.focus()
    nameInputRef.value?.select()
  })
}

async function saveName() {
  if (!store.activeSession || !editingName.value) return
  editingName.value = false
  const newName = editNameValue.value.trim()
  if (!newName || newName === (store.activeSession.name || '')) return
  await store.renameSession(store.activeSession.id, newName)
}

function cancelEditName() {
  editingName.value = false
  editNameValue.value = ''
}

const isRateLimitError = computed(() => {
  return store.error ? store.error.toLowerCase().includes('rate limit') : false
})


const DOCKED_MIN_WIDTH = 320
const DOCKED_MAX_WIDTH = 800

// FAR-2547: docked panel height. Use dynamic viewport height where supported so
// the panel bottom is not hidden behind mobile browser chrome; 100vh is the
// fallback for browsers without dvh.
function dockedPanelHeight(): string {
  return typeof CSS !== 'undefined' &&
    typeof CSS.supports === 'function' &&
    CSS.supports('height', '100dvh')
    ? '100dvh'
    : '100vh'
}

const panelClasses = computed(() => ({
  "assistant-floating": store.panelState === "floating",
  "assistant-docked": store.panelState === "docked",
  "assistant-maximised": store.panelState === "maximised",
}));

const panelStyle = computed(() => {
  if (store.panelState === "maximised") return {};
  if (store.panelState === "docked") {
    const clamped = Math.min(Math.max(store.panelSize.width, DOCKED_MIN_WIDTH), DOCKED_MAX_WIDTH)
    return { width: `${clamped}px`, height: dockedPanelHeight() };
  }
  return {
    left: `${store.panelPosition.x}px`,
    top: `${store.panelPosition.y}px`,
    width: `${store.panelSize.width}px`,
    height: `${store.panelSize.height}px`,
  };
});

const dragging = ref(false);
const dragStart = ref({ x: 0, y: 0, posX: 0, posY: 0 });
const resizing = ref(false);
const resizeStart = ref({ x: 0, y: 0, w: 0, h: 0 });

function startDrag(e: MouseEvent) {
  if (store.panelState !== "floating") return;
  dragging.value = true;
  dragStart.value = {
    x: e.clientX,
    y: e.clientY,
    posX: store.panelPosition.x,
    posY: store.panelPosition.y,
  };
  document.addEventListener("mousemove", onDrag);
  document.addEventListener("mouseup", stopDrag);
}

function onDrag(e: MouseEvent) {
  if (!dragging.value) return;
  store.updatePosition({
    x: Math.max(8, Math.min(dragStart.value.posX + (e.clientX - dragStart.value.x), window.innerWidth - 340)),
    y: Math.max(8, Math.min(dragStart.value.posY + (e.clientY - dragStart.value.y), window.innerHeight - 100)),
  });
}

function stopDrag() {
  dragging.value = false;
  document.removeEventListener("mousemove", onDrag);
  document.removeEventListener("mouseup", stopDrag);
}

function handleTitlebarArrowKey(e: KeyboardEvent, dx: number, dy: number) {
  const tag = (e.target as HTMLElement | null)?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA") return;
  if (store.panelState !== "floating") return;
  e.preventDefault();
  nudgePanel(dx, dy);
}

function nudgePanel(dx: number, dy: number) {
  if (store.panelState !== "floating") return;
  store.updatePosition({
    x: store.panelPosition.x + dx,
    y: store.panelPosition.y + dy,
  });
}

function startResize(e: MouseEvent) {
  resizing.value = true;
  resizeStart.value = {
    x: e.clientX,
    y: e.clientY,
    w: store.panelSize.width,
    h: store.panelSize.height,
  };
  document.addEventListener("mousemove", onResize);
  document.addEventListener("mouseup", stopResize);
}

function onResize(e: MouseEvent) {
  if (!resizing.value) return;
  const maxW = store.panelState === "docked" ? DOCKED_MAX_WIDTH : window.innerWidth - 16
  store.updateSize({
    width: Math.min(Math.max(DOCKED_MIN_WIDTH, resizeStart.value.w + (e.clientX - resizeStart.value.x)), maxW),
    height: Math.min(Math.max(400, resizeStart.value.h + (e.clientY - resizeStart.value.y)), window.innerHeight - 40),
  });
}

function formatTranscript(): string {
  const session = store.activeSession
  const sessionName = session?.name || (session?.session_number ? `Session #${session.session_number}` : "Assistant Chat")
  const date = new Date().toISOString().split("T")[0]
  const lines: string[] = [
    `# ${sessionName}`,
    `Exported: ${date}`,
    `Messages: ${store.messages.length}`,
    "---",
    "",
  ]
  for (const msg of store.messages) {
    const roleLabels: Record<string, string> = {
      user: "**You:**",
      assistant: "**Assistant:**",
      tool_use: "**Tool Use:**",
      tool_result: "**Tool Result:**",
      summary: "",
    }
    const label = roleLabels[msg.role] ?? `**${msg.role}:**`
    const content = msg.content ?? ""
    if (label) lines.push(label)
    if (content) lines.push("", content, "")
    if (msg.tool_results_json) {
      lines.push("", "```json", JSON.stringify(msg.tool_results_json, null, 2), "```", "")
    }
    lines.push("---", "")
  }
  return lines.join("\n")
}

function exportTranscript() {
  const text = formatTranscript()
  const session = store.activeSession
  const filename = `assistant-transcript-${session?.session_number ?? session?.id ?? "chat"}-${new Date().toISOString().split("T")[0]}.md`
  const blob = new Blob([text], { type: "text/markdown;charset=utf-8" })
  const url = URL.createObjectURL(blob)
  const a = document.createElement("a")
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

function stopResize() {
  resizing.value = false;
  document.removeEventListener("mousemove", onResize);
  document.removeEventListener("mouseup", stopResize);
}

async function handleNewSession() {
  try {
    const session = await store.createSession();
    if (session) {
      if (store.panelState !== 'closed') {
        store.setPanelState("floating");
      }
      activeTab.value = "chat";
    }
  } catch (e) {
    console.error("Failed to create session:", e);
  }
}

function onWindowResize() {
  if (store.panelState === "floating") {
    store.reclampPosition()
  }
}

watch(() => store.requestRename, () => {
  if (store.requestRename > 0) startEditName()
})

onMounted(async () => {
  window.addEventListener("resize", onWindowResize)
  // Clamp any stale persisted position/size from a previous viewport so the
  // panel cannot render off-screen or cover the full viewport on mount. Skip
  // entirely when closed: there is nothing to render, so writing back the
  // (unchanged) size would be a redundant storage write on every mount.
  if (store.panelState !== 'closed') {
    if (store.panelState === 'floating') {
      store.reclampPosition()
    }
    store.updateSize(store.panelSize)
  }
  await store.fetchSessions();
  const savedId = store.activeSessionId
  if (savedId && store.sessions.some(s => s.id === savedId)) {
    await store.loadSession(savedId)
  } else if (!store.activeSessionId) {
    await handleNewSession();
  }
});

onUnmounted(() => {
  window.removeEventListener("resize", onWindowResize)
  document.removeEventListener("mousemove", onDrag);
  document.removeEventListener("mouseup", stopDrag);
  document.removeEventListener("mousemove", onResize);
  document.removeEventListener("mouseup", stopResize);
});
</script>

<style scoped>
@reference "../../style.css";
.assistant-panel {
  @apply fixed z-40 flex flex-col border rounded-lg shadow-2xl overflow-hidden;
  background-color: hsl(var(--background));
  border-color: hsl(var(--border));
}

@media (prefers-reduced-motion: no-preference) {
  .assistant-panel {
    transition:
      width 150ms ease,
      height 150ms ease,
      left 150ms ease,
      top 150ms ease;
  }
}
.assistant-floating {
  border-radius: var(--radius-lg);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.3);
}
.assistant-docked {
  top: 0;
  right: 0;
  border-radius: 0;
  border-top: none;
  border-bottom: none;
  border-right: none;
  /* The docked panel is an overlay, not a layout column: AppLayout no longer
     reserves padding-right for it, so this shadow is what visually separates
     the panel from the full-width content flowing underneath it. */
  box-shadow: -12px 0 32px rgba(0, 0, 0, 0.35);
}
.assistant-maximised {
  inset: 0;
  border-radius: 0;
}
.assistant-titlebar {
  @apply flex items-center px-3 py-2 border-b select-none cursor-grab;
  background-color: hsl(var(--card));
  border-color: hsl(var(--border));
  min-height: 40px;
}
.assistant-titlebar:active {
  cursor: grabbing;
}
.assistant-pulse-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background-color: hsl(var(--primary));
}

@media (prefers-reduced-motion: no-preference) {
  .assistant-pulse-dot {
    animation: pulse-dot 1.5s ease-in-out infinite;
  }
}
@keyframes pulse-dot {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.5;
    transform: scale(0.8);
  }
}
.assistant-body {
  @apply flex flex-1 overflow-hidden;
}
.assistant-sidebar {
  @apply w-64 border-r overflow-auto shrink-0 transition-transform motion-reduce:transition-none;
  background-color: hsl(var(--card));
  border-color: hsl(var(--border));
}
.assistant-sidebar:not(.open) {
  display: none;
}
.assistant-main {
  @apply flex flex-col flex-1 overflow-hidden;
}
.assistant-chat-tabs {
  background-color: hsl(var(--card));
}
.assistant-floating-btn {
  @apply fixed bottom-6 right-6 z-50 flex items-center justify-center rounded-full shadow-lg transition-all motion-reduce:transition-none;
  width: 48px;
  height: 48px;
  background-color: hsl(var(--primary));
  color: hsl(var(--primary-foreground));
  border: 1px solid hsla(var(--primary) / 0.3);
}
.assistant-floating-btn:hover {
  transform: scale(1.05);
  box-shadow: 0 4px 20px hsla(var(--primary) / 0.3);
}
.assistant-resize-handle {
  position: absolute;
  bottom: 0;
  right: 0;
  width: 24px;
  height: 24px;
  cursor: nwse-resize;
  background: linear-gradient(135deg, transparent 50%, hsl(var(--border)) 50%);
}
.assistant-name-input {
  @apply rounded px-1 py-0 text-sm font-semibold outline-none flex-1 min-w-0;
  background-color: hsl(var(--background));
  border: 1px solid hsl(var(--ring));
  color: hsl(var(--foreground));
  min-width: 60px;
}
</style>
