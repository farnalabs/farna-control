<template>
  <div class="assistant-only-view flex h-screen h-screen-dvh flex-col overflow-hidden bg-background" data-testid="assistant-only-view" data-assistant-context="off">
    <h1 class="sr-only">{{ $t('components.assistant.AssistantOnlyView.assistant_title') }}</h1>

    <div
      v-if="gateState === 'checking'"
      class="flex flex-1 items-center justify-center"
      data-testid="assistant-only-loading"
    >
      <output class="text-sm text-muted-foreground" aria-live="polite">{{ $t('common.loading') }}</output>
    </div>

    <div
      v-else-if="gateState === 'unavailable'"
      class="flex flex-1 items-center justify-center p-8"
      data-testid="assistant-only-unavailable"
      aria-live="polite"
    >
      <div class="max-w-md space-y-2 text-center">
        <h2 class="text-lg font-semibold">{{ $t('components.assistant.AssistantOnlyView.assistant_unavailable') }}</h2>
        <p class="text-sm text-muted-foreground">{{ unavailableDescription }}</p>
        <div class="flex items-center justify-center gap-2">
          <Button
            v-if="canRetry"
            size="sm"
            data-testid="assistant-only-retry"
            @click="retryAccess"
          >
            {{ $t('components.assistant.AssistantOnlyView.retry') }}
          </Button>
          <Button variant="secondary" size="sm" data-testid="assistant-only-return-home" @click="returnHome">
            {{ $t('components.assistant.AssistantOnlyView.return_home') }}
          </Button>
        </div>
      </div>
    </div>

    <div
      v-else-if="store.sessionsLoading"
      class="flex flex-1 items-center justify-center"
      data-testid="assistant-only-loading"
    >
      <output class="text-sm text-muted-foreground" aria-live="polite">{{ $t('common.loading') }}</output>
    </div>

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
import { ref, computed, onMounted, watch } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import Button from '../components/ui/Button.vue'
import { useAssistantStore } from '@/composables/useAssistantStore'
import { usePlanStore } from '@/stores/planStore'
import { useAssistantPermissions, useAssistantCapabilities } from '@/composables/useAssistantPermissions'
import AssistantChat from '@/components/assistant/AssistantChat.vue'
import EmptyState from '@/components/shared/EmptyState.vue'

const router = useRouter()
const { t } = useI18n()
const store = useAssistantStore()
const planStore = usePlanStore()
const { canUseAssistant } = useAssistantPermissions()
const {
  canChat,
  canReadUi,
  tier: capabilitiesTier,
  error: capabilitiesError,
  load: loadCapabilities,
} = useAssistantCapabilities({ autoLoad: false })
watch(
  canReadUi,
  (enabled) => {
    store.setUiReadEnabled(enabled)
  },
  { immediate: true },
)
const chatRef = ref<InstanceType<typeof AssistantChat> | null>(null)
const planCheckFailed = ref(false)
const capabilityCheckFailed = ref(false)

/**
 * The page gate is fail-closed: it stays on the loading state until the role,
 * plan (dev-mode visibility + the assistant feature flag) and capability tier
 * have all been checked. Any failed check settles on the unavailable state and
 * no assistant request is made beyond what the check itself required.
 */
const gateState = ref<'checking' | 'unavailable' | 'ready'>(
  canUseAssistant.value ? 'checking' : 'unavailable',
)

const canRetry = computed(
  () => canUseAssistant.value && (planCheckFailed.value || capabilityCheckFailed.value),
)

const unavailableDescription = computed(() => {
  if (!canUseAssistant.value) {
    return t('components.assistant.AssistantOnlyView.assistant_role_required_desc')
  }
  if (planCheckFailed.value || capabilityCheckFailed.value) {
    return t('components.assistant.AssistantOnlyView.assistant_check_failed_desc')
  }
  if (!planStore.devMode) {
    return t('components.assistant.AssistantOnlyView.assistant_unavailable_desc')
  }
  return t('components.assistant.AssistantOnlyView.assistant_feature_disabled_desc')
})

function returnHome() {
  router.push('/')
}

async function startNew() {
  chatRef.value?.disconnect()
  await store.createSession()
}

async function evaluateAccess(): Promise<boolean> {
  planCheckFailed.value = false
  capabilityCheckFailed.value = false
  if (!canUseAssistant.value) return false
  if (!planStore.loaded) {
    await planStore.fetchPlan().catch((err: unknown) => {
      console.warn('[assistant-only] failed to load the plan for the access check:', err)
    })
  }
  if (!planStore.loaded) {
    planCheckFailed.value = true
    return false
  }
  // Fail closed: a hidden/unreleased surface or a disabled assistant feature
  // flag refuses the page.
  if (!planStore.devMode || !planStore.featureEnabled('assistant')) {
    return false
  }
  await loadCapabilities()
  if (capabilitiesError.value !== null) {
    capabilityCheckFailed.value = true
    return false
  }
  if (!canChat.value) {
    // A well-formed disabled tier is a policy refusal; any other tier that
    // reports no chat capability is a malformed answer and reads as a failed
    // check so the user is offered a retry.
    capabilityCheckFailed.value = capabilitiesTier.value !== 'disabled'
    return false
  }
  return true
}

async function loadConversation(): Promise<void> {
  await store.fetchSessions()
  if (store.activeSessionId && store.sessions.some(s => s.id === store.activeSessionId)) {
    await store.loadSession(store.activeSessionId)
  } else if (store.activeSessionId) {
    store.activeSessionId = null
    store.messages = []
  }
}

async function enterPage(): Promise<void> {
  const permitted = await evaluateAccess()
  if (!permitted) {
    gateState.value = 'unavailable'
    return
  }
  gateState.value = 'ready'
  await loadConversation()
}

async function retryAccess(): Promise<void> {
  gateState.value = 'checking'
  await enterPage()
}

onMounted(enterPage)
</script>
