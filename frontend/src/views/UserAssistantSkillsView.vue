<template>
  <div class="page-wide">
    <PageHeader :title="$t('views.UserAssistantSkillsView.my_assistant_skills')" :subtitle="$t('views.UserAssistantSkillsView.manage_your_personal_skills_for_the_assistant_ai_assistant')">
      <template #right>
        <Button v-if="canUseAssistant" class="border border-primary/30" data-testid="assistant-user-skills-add" @click="skillDialogRef?.openCreate()">
          {{ $t('views.UserAssistantSkillsView.add_skill') }}
        </Button>
      </template>
    </PageHeader>
    <p v-if="!canUseAssistant" class="mb-4 text-sm text-muted-foreground" data-testid="assistant-user-skills-read-only">
      {{ $t('views.UserAssistantSkillsView.read_only_role_notice') }}
    </p>
    <LoadingSpinner v-if="loading" />
    <ErrorAlert v-else-if="loadError" :message="loadError" :on-retry="loadSkills" />
    <EmptyState
      v-else-if="skills.length === 0"
      :title="$t('views.UserAssistantSkillsView.no_personal_skills_configured')"
      :description="canUseAssistant ? $t('views.UserAssistantSkillsView.no_skills_description') : undefined"
    />
    <template v-else>
      <div class="table-wrapper">
        <table class="w-full text-left text-sm">
          <thead>
            <tr>
              <th class="table-header">{{ $t('views.UserAssistantSkillsView.name') }}</th>
              <th class="table-header">{{ $t('views.UserAssistantSkillsView.description') }}</th>
              <th class="table-header">{{ $t('views.UserAssistantSkillsView.triggers') }}</th>
              <th class="table-header">{{ $t('common.active') }}</th>
              <th class="table-header table-cell-numeric">{{ $t('views.UserAssistantSkillsView.actions') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border">
            <tr
              v-for="(skill, index) in skills"
              :key="rowKey(skill, index)"
              :data-testid="`assistant-user-skill-row-${rowKey(skill, index)}`"
              class="transition-colors hover:bg-muted/30"
            >
              <td class="table-cell font-medium">{{ skill.name }}</td>
              <td class="table-cell text-muted-foreground max-w-xs truncate" v-tooltip.top="skill.description || $t('views.UserAssistantSkillsView.empty_value')">{{ skill.description || $t('views.UserAssistantSkillsView.empty_value') }}</td>
              <td class="table-cell">
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="trigger in (skill.triggers || [])"
                    :key="trigger"
                    class="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground"
                  >
                    {{ trigger }}
                  </span>
                  <span v-if="!skill.triggers?.length" class="text-xs text-muted-foreground">{{ $t('views.UserAssistantSkillsView.empty_value') }}</span>
                </div>
              </td>
              <td class="table-cell">
                <button
                  type="button"
                  :data-testid="`assistant-user-skill-toggle-${rowKey(skill, index)}`"
                  class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium transition-colors"
                  :class="skill.active ? 'bg-success/10 text-success-text' : 'bg-muted text-muted-foreground'"
                  :disabled="!canUseAssistant || !!skillToggling[skill.id]"
                  :aria-pressed="skill.active"
                  @click="toggleSkillActive(skill)"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full"
                    :class="skill.active ? 'bg-success' : 'bg-muted-foreground'"
                  />
                  {{ skillToggling[skill.id] ? $t('views.UserAssistantSkillsView.loading') : (skill.active ? $t('views.UserAssistantSkillsView.active') : $t('views.UserAssistantSkillsView.inactive')) }}
                </button>
              </td>
              <td class="table-cell-numeric">
                <div v-if="canUseAssistant" class="flex items-center justify-end gap-1">
                  <Button variant="ghost" size="sm"
                    :data-testid="`assistant-user-skill-edit-${rowKey(skill, index)}`"
                    class="rounded p-1 text-muted-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    :aria-label="$t('views.AdminAssistantView.edit_skill')"
                    :title="$t('views.AdminAssistantView.edit_skill')"
                    @click="skillDialogRef?.openEdit(skill)"
                  >
                    <Pencil class="h-4 w-4" aria-hidden="true" focusable="false" />
                  </Button>
                  <Button
                    type="button"
                    variant="danger-text"
                    class="rounded p-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    :data-testid="`assistant-user-skill-delete-${rowKey(skill, index)}`"
                    :aria-label="$t('views.AdminAssistantView.delete_skill')"
                    :title="$t('components.assistant.AssistantSkillDialog.delete_skill')"
                    @click="skillDialogRef?.openDelete(skill)"
                  >
                    <Trash2 class="h-4 w-4" aria-hidden="true" focusable="false" />
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <ErrorAlert v-if="skillToggleError" compact class="mx-4 mt-2" :message="skillToggleError" :retryable="false" />
    </template>
    <AssistantSkillDialog
      ref="skillDialogRef"
      :create-description="$t('views.UserAssistantSkillsView.create_description')"
      :edit-description="$t('views.UserAssistantSkillsView.edit_description')"
      create-endpoint="/api/v1/me/assistant/skills"
      update-endpoint="/api/v1/me/assistant/skills/{skill_id}"
      delete-endpoint="/api/v1/me/assistant/skills/{skill_id}"
      @saved="loadSkills"
    /></div>
</template>
<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import Button from '../components/ui/Button.vue'
import { Pencil, Trash2 } from '@lucide/vue'
import { api } from '../lib/api/client'
import { useDataFetch } from '../composables/useDataFetch'
import { formatApiError } from '../lib/api/formatError'
import { useAssistantStore } from '../composables/useAssistantStore'
import { useAssistantPermissions } from '../composables/useAssistantPermissions'
import PageHeader from '../components/shared/PageHeader.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import AssistantSkillDialog from '../components/assistant/AssistantSkillDialog.vue'
import type { SkillItem } from '../types/assistant'

const assistantStore = useAssistantStore()
const { canUseAssistant } = useAssistantPermissions()
const skillToggleError = ref<string | null>(null)
const skillToggling = ref<Record<string, boolean>>({})

const skillDialogRef = ref<InstanceType<typeof AssistantSkillDialog> | null>(null)

const { loading, error: loadError, data: skillsResp, load: loadSkills } = useDataFetch<SkillItem[]>(
  () => api.GET('/api/v1/me/assistant/skills'),
  { initialValue: [] },
)

const skills = computed(() => skillsResp.value ?? [])

// FAR-2714: the row testids must never interpolate `undefined`. The API
// contract guarantees `id`; fall back to the list position if a payload ever
// omits it, so both the row key and every testid stay defined and unique.
function rowKey(skill: SkillItem, index: number): string {
  return skill.id || `skill-${index}`
}

watch(skillsResp, () => {
  assistantStore.signalSkillsChanged()
}, { immediate: true })

async function toggleSkillActive(skill: SkillItem) {
  if (skillToggling.value[skill.id]) return
  const newActive = !skill.active
  skillToggleError.value = null
  skillToggling.value = { ...skillToggling.value, [skill.id]: true }
  try {
    const { data, error: err } = await api.PUT('/api/v1/me/assistant/skills/{skill_id}', {
      params: { path: { skill_id: skill.id } },
      body: { active: newActive },
    })
    if (err) {
      skillToggleError.value = `Failed to toggle skill: ${formatApiError(err)}`
      return
    }
    if (data) {
      const idx = skills.value.findIndex((s) => s.id === skill.id)
      if (idx !== -1 && skillsResp.value) {
        // query data is deep-readonly (FAR-630): replace the whole array
        // through the writable computed instead of writing one element
        skillsResp.value = skillsResp.value.map((s, i) => (i === idx ? (data as SkillItem) : s))
      }
    }
    assistantStore.signalSkillsChanged()
  } catch (e: unknown) {
    skillToggleError.value = `Failed to toggle skill: ${formatApiError(e)}`
  } finally {
    delete skillToggling.value[skill.id]
  }
}
</script>
