<template>
  <div class="space-y-1.5">
    <span v-if="label" class="text-sm font-medium leading-none">
      {{ label }}
    </span>
    <div class="relative">
      <MenuButton
        v-model:open="open"
        aria-haspopup="menu"
        panel-role="menu"
        :panel-label="$t('components.OwnershipPicker.select_ownership')"
        class="flex w-full items-center justify-between rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background placeholder:text-muted-foreground hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 disabled:cursor-not-allowed disabled:opacity-50 [&>svg]:shrink-0 transition-colors"
        panel-class="absolute left-0 top-full z-30 mt-1 w-full min-w-[200px] rounded-lg border border-border bg-card p-1 shadow-lg"
      >
        <template #trigger>
          <span v-if="selectedLabel">{{ selectedLabel }}</span>
          <span v-else class="text-muted-foreground">{{ $t('components.OwnershipPicker.select_ownership') }}</span>
          <ChevronDown
            class="h-4 w-4 text-muted-foreground transition-transform duration-200"
            :class="open && 'rotate-180'"
          />
        </template>

        <template #panel="{ close }">
          <MenuItem
            data-testid="ownership-picker-org"
            class="relative flex w-full cursor-default select-none items-center rounded-sm px-2 py-1.5 text-sm outline-none hover:bg-accent hover:text-accent-foreground focus-visible:bg-accent focus-visible:text-accent-foreground"
            :class="{
              'bg-accent text-accent-foreground':
                modelValue?.visibility === 'org' && !modelValue?.owner_team_id,
            }"
            @click="onOrgClick($event, close)"
            @keydown.enter="onOrgKeydown($event, close)"
            @keydown.space.prevent="onOrgKeydown($event, close)"
          >
            <Globe class="mr-2 h-4 w-4 text-muted-foreground shrink-0" />
            <span class="flex-1">{{ $t('components.OwnershipPicker.orgwide') }}</span>
            <span class="text-xs text-muted-foreground">{{ $t('components.OwnershipPicker.everyone_in_the_org') }}</span>
          </MenuItem>
          <hr
            v-if="teams.length > 0"
            role="presentation"
            class="my-1 border-border"
          />
          <template v-if="loading">
            <div role="presentation" class="px-2 py-4 text-center text-sm text-muted-foreground">
              {{ $t('components.OwnershipPicker.loading_teams') }}
            </div>
          </template>
          <template v-else-if="fetchError">
            <div role="presentation" class="px-2 py-4 text-center text-sm text-destructive">
              {{ fetchError }}
            </div>
          </template>
          <template v-else-if="teams.length > 0">
            <div role="presentation" class="px-2 py-1.5 text-xs font-medium text-muted-foreground">
              {{ $t('components.OwnershipPicker.teams_header') }}
            </div>
            <MenuItem
              v-for="team in teams"
              :key="team.id"
              :data-testid="`ownership-picker-team-${team.id}`"
              class="relative flex w-full cursor-default select-none items-center rounded-sm px-2 py-1.5 text-sm outline-none hover:bg-accent hover:text-accent-foreground focus-visible:bg-accent focus-visible:text-accent-foreground"
              :class="{
                'bg-accent text-accent-foreground':
                  modelValue?.owner_team_id === team.id,
              }"
              @click="onTeamClick($event, team, close)"
              @keydown.enter="onTeamKeydown($event, team, close)"
              @keydown.space.prevent="onTeamKeydown($event, team, close)"
            >
              <Users class="mr-2 h-4 w-4 text-muted-foreground shrink-0" />
              <span class="flex-1">{{ team.name }}</span>
              <span class="text-xs text-muted-foreground"
                >{{ team.member_count }}
                {{ team.member_count === 1 ? $t('components.OwnershipPicker.member') : $t('components.OwnershipPicker.members') }}</span
              >
            </MenuItem>
          </template>
        </template>
      </MenuButton>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from "vue";
import { useI18n } from "vue-i18n";
import { ChevronDown, Globe, Users } from "@lucide/vue";
import MenuButton from "./ui/MenuButton.vue";
import MenuItem from "./ui/MenuItem.vue";
import { api } from "../lib/api/client";
import type { components } from "../lib/api/client";

type TeamItem = components["schemas"]["AdminTeamItem"];

export interface OwnershipValue {
  owner_team_id: string | null;
  visibility: "org" | "team";
}

const props = defineProps<{
  modelValue?: OwnershipValue | null;
  label?: string;
}>();

const emit = defineEmits<{
  (e: "update:modelValue", value: OwnershipValue): void;
}>();

const { t } = useI18n();

const open = ref(false);
const teams = ref<TeamItem[]>([]);
const loading = ref(true);
const fetchError = ref<string | null>(null);

const selectedLabel = computed(() => {
  if (!props.modelValue) return null;
  if (props.modelValue.visibility === "org") return t("components.OwnershipPicker.orgwide");
  const team = teams.value.find(
    (t) => t.id === props.modelValue?.owner_team_id,
  );
  return team?.name ?? t("components.OwnershipPicker.unknown_team");
});

function selectOrg(close: (restoreFocus?: boolean) => void) {
  emit("update:modelValue", { owner_team_id: null, visibility: "org" });
  close(true);
}

function selectTeam(team: TeamItem, close: (restoreFocus?: boolean) => void) {
  emit("update:modelValue", { owner_team_id: team.id, visibility: "team" });
  close(true);
}

// MenuItem re-emits its keyboard activation as a click, carrying the original
// KeyboardEvent; the explicit keydown handlers below are the keyboard path, so
// only a real pointer click activates through `@click`. Without the split one
// Enter/Space press would apply the selection twice.
function onOrgClick(event: Event, close: (restoreFocus?: boolean) => void) {
  if (!(event instanceof MouseEvent)) return;
  selectOrg(close);
}

function onOrgKeydown(event: KeyboardEvent, close: (restoreFocus?: boolean) => void) {
  if (event.repeat) return;
  event.preventDefault();
  selectOrg(close);
}

function onTeamClick(event: Event, team: TeamItem, close: (restoreFocus?: boolean) => void) {
  if (!(event instanceof MouseEvent)) return;
  selectTeam(team, close);
}

function onTeamKeydown(event: KeyboardEvent, team: TeamItem, close: (restoreFocus?: boolean) => void) {
  if (event.repeat) return;
  event.preventDefault();
  selectTeam(team, close);
}

async function loadTeams() {
  loading.value = true;
  fetchError.value = null;
  try {
    const { data, error } = await api.GET("/api/v1/admin/teams");
    if (error) {
      fetchError.value = t("components.OwnershipPicker.failed_to_load_teams");
    } else if (data) {
      teams.value = data.items;
    }
  } catch (e: unknown) {
    fetchError.value = e instanceof Error ? e.message : t("components.OwnershipPicker.failed_to_load_teams");
  } finally {
    loading.value = false;
  }
}

onMounted(loadTeams);
</script>
