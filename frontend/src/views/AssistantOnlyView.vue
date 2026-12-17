<template>
  <div class="assistant-only-view flex h-screen h-screen-dvh flex-col overflow-hidden bg-background" data-testid="assistant-only-view">
    <header class="flex items-center justify-between gap-3 border-b bg-card px-4 py-2">
      <div class="flex min-w-0 items-center gap-2">
        <div class="flex items-center justify-center rounded-lg bg-primary/10 p-1.5">
          <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">
            <rect width="18" height="10" x="3" y="11" rx="2" />
            <circle cx="12" cy="5" r="2" />
            <path d="M12 7v4" />
            <line x1="8" y1="16" x2="8" y2="16" />
            <line x1="16" y1="16" x2="16" y2="16" />
          </svg>
        </div>
        <div class="min-w-0">
          <h1 class="truncate text-sm font-semibold">{{ $t('components.assistant.AssistantOnlyView.assistant_title') }}</h1>
          <span class="text-xs text-muted-foreground">{{ $t('components.assistant.AssistantOnlyView.assistant_only_mode') }}</span>
        </div>
      </div>
      <Button variant="secondary" size="sm" data-testid="assistant-only-return-home" @click="returnHome">
        <ArrowLeft class="mr-1 h-3.5 w-3.5" aria-hidden="true" />
        {{ $t('components.assistant.AssistantOnlyView.return_home') }}
      </Button>
    </header>

    <div
      class="border-b bg-primary/5 px-4 py-1.5 text-xs text-muted-foreground"
      data-testid="assistant-only-banner"
    >
      {{ $t('components.assistant.AssistantOnlyView.banner') }}
    </div>

    <template v-if="assistantUnavailable">
      <div class="flex flex-1 items-center justify-center p-8" data-testid="assistant-only-unavailable">
        <div class="max-w-md space-y-2 text-center">
          <h2 class="text-lg font-semibold">{{ $t('components.assistant.AssistantOnlyView.assistant_unavailable') }}</h2>
          <p class="text-sm text-muted-foreground">{{ unavailableDescription }}</p>
          <Button variant="secondary" size="sm" data-testid="assistant-only-return-home" @click="returnHome">
            {{ $t('components.assistant.AssistantOnlyView.return_home') }}
          </Button>
        </div>
      </div>
    </template>

    <template v-else-if="store.sessionsLoading">
      <div class="flex flex-1 items-center justify-center">
        <span class="text-sm text-muted-foreground">{{ $t('common.loading') }}</span>
      </div>
    </template>

    <template v-else>
      <div
        v-if="!store.activeSessionId"
        class="flex flex-1 items-center justify-center p-8"
        data-testid="assistant-only-empty"
      >
        <EmptyState
          :title="$t('components.assistant.AssistantOnlyView.no_conversation_yet')"
          :description="$t('components.assistant.AssistantOnlyView.start_new')"
        >
          <Button size="sm" data-testid="assistant-only-new-conversation" @click="startNew">
            {{ $t('components.assistant.AssistantOnlyView.new_conversation') }}
          </Button>
        </EmptyState>
      </div>

      <div v-else class="flex flex-1 flex-col overflow-hidden" data-testid="assistant-only-chat">
        <div class="flex items-center justify-end border-b px-3 py-1.5">
          <Button size="sm" variant="secondary" data-testid="assistant-only-new-conversation" @click="startNew">
            {{ $t('components.assistant.AssistantOnlyView.new_conversation') }}
          </Button>
        </div>
        <AssistantChat ref="chatRef" assistantOnly class="flex-1 overflow-hidden" />
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import Button from '../components/ui/Button.vue'
import { ArrowLeft } from '@lucide/vue'
import { useAssistantStore } from '@/composables/useAssistantStore'
import { usePlanStore } from '@/stores/planStore'
import { useAssistantPermissions } from '@/composables/useAssistantPermissions'
import AssistantChat from '@/components/assistant/AssistantChat.vue'
import EmptyState from '@/components/shared/EmptyState.vue'

const router = useRouter()
const { t } = useI18n()
const store = useAssistantStore()
const planStore = usePlanStore()
const { canUseAssistant } = useAssistantPermissions()
const chatRef = ref<InstanceType<typeof AssistantChat> | null>(null)

const assistantUnavailable = computed(() => !canUseAssistant.value || !planStore.devMode)

const unavailableDescription = computed(() =>
  canUseAssistant.value
    ? t('components.assistant.AssistantOnlyView.assistant_unavailable_desc')
    : t('components.assistant.AssistantOnlyView.assistant_role_required_desc'),
)

function returnHome() {
  router.push('/')
}

async function startNew() {
  chatRef.value?.disconnect()
  await store.createSession()
}

onMounted(async () => {
  if (!canUseAssistant.value) return
  if (!planStore.loaded) {
    await planStore.fetchPlan().catch(() => {})
  }
  await store.fetchSessions()
  if (store.activeSessionId && store.sessions.some(s => s.id === store.activeSessionId)) {
    await store.loadSession(store.activeSessionId)
  } else if (store.activeSessionId) {
    store.activeSessionId = null
    store.messages = []
  }
})
</script>
