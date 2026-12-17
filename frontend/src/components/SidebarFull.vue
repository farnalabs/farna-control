<template>
  <div class="flex flex-col flex-1 min-h-0">
    <div class="mb-6 flex items-start gap-2.5 pl-1">
      <router-link to="/" class="flex min-w-0 items-start gap-2.5">
        <LogoMark :size="24" transparent class="mt-0.5 shrink-0 text-foreground" />
        <!-- The name and tier badge stack: "Farna Control" plus a badge does not
             fit one row in the 256px sidebar, and the name must never wrap. -->
        <span class="flex min-w-0 flex-col items-start gap-1">
          <span data-testid="sidebar-product-name" class="whitespace-nowrap text-lg font-bold leading-tight tracking-tight">{{ $t('components.AppLayout.modulo') }}</span>
          <Badge v-if="planStore.currentTier" data-testid="sidebar-tier-badge" variant="neutral" class="max-w-full truncate border border-border text-[10px] px-1.5 py-0 leading-none">
            {{ planStore.getTierLabel(planStore.currentTier) }}
          </Badge>
        </span>
      </router-link>
      <button
        type="button"
        @click="$emit('collapse')"
        class="ml-auto shrink-0 rounded-md p-1.5 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
        :aria-label="$t('components.AppLayout.collapse_sidebar')"
      >
        <ChevronLeft class="h-4 w-4" aria-hidden="true" />
      </button>
    </div>

    <div class="flex items-center gap-2 pt-2 pb-2 border-b mb-2">
      <!-- Both links name the visible text they display (the initial and the
           identity), which is what WCAG 2.5.3 requires — an accessible name
           that does not contain the visible label is the
           label-content-name-mismatch violation this fixes. -->
      <router-link
        to="/admin/my-profile"
        class="avatar-ring"
        :aria-label="$t('components.AppLayout.user_profile_link', { label: userInitial })"
      >
        <div
          class="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/10 text-xs font-bold text-primary-text"
          :title="userEmail"
        >
          {{ userInitial }}
        </div>
      </router-link>
      <div class="min-w-0 flex-1">
        <router-link
          to="/admin/my-profile"
          class="flex min-h-6 min-w-6 items-center text-sm text-muted-foreground hover:text-foreground transition-colors"
          :aria-label="$t('components.AppLayout.user_profile_link', { label: userEmail })"
        >
          <span class="min-w-0 truncate">{{ userEmail }}</span>
        </router-link>
        <router-link
          to="/settings/features"
          class="mt-2 flex min-h-6 min-w-6 items-center text-xs text-muted-foreground hover:text-foreground transition-colors"
          data-testid="sidebar-full-features-link"
        >
          {{ $t('components.AppLayout.features') }}
        </router-link>
      </div>
    </div>

    <div class="flex items-center justify-between pb-2 mb-1 gap-2">
      <div class="flex items-center gap-1">
        <NotificationBell />
        <button
          type="button"
          @click="$emit('open-command-palette')"
          class="rounded-md p-1.5 text-muted-foreground hover:text-foreground hover:bg-muted transition-colors"
          :aria-label="$t('components.AppLayout.search_pages')"
        >
          <Search class="h-[18px] w-[18px]" aria-hidden="true" />
        </button>
      </div>
      <label for="applayout-field-2" class="toggle-switch" :class="isLight ? 'light' : 'dark'">
        <span class="track">
          <span class="thumb" />
        </span>
        <span class="flex items-center gap-1">
          <Sun v-if="isLight" class="h-3 w-3" aria-hidden="true" />
          <Moon v-else class="h-3 w-3" aria-hidden="true" />
        </span>
        <Checkbox
          bare
          id="applayout-field-2"
          class="sr-only"
          :aria-label="$t('components.AppLayout.toggle_theme')"
          :model-value="isLight"
          @update:model-value="$emit('toggle-theme')"
        />
      </label>
      <div class="flex-1" />
    </div>

    <SidebarNav
      class="flex-1"
      :is-system-admin="isSystemAdmin"
      :user-role="userRole"
      :user-permissions="userPermissions"
      @navigate="$emit('navigate')"
    />

    <SidebarFooter @logout="$emit('logout')" />
  </div>
</template>

<script setup lang="ts">
import { usePlanStore } from "../stores/planStore";
import Badge from "./ui/Badge.vue";
import Checkbox from "./ui/Checkbox.vue";
import LogoMark from "./LogoMark.vue";
import NotificationBell from "./NotificationBell.vue";
import SidebarFooter from "./SidebarFooter.vue";
import SidebarNav from "./SidebarNav.vue";
import { ChevronLeft, Moon, Search, Sun } from "@lucide/vue";

const planStore = usePlanStore();

defineProps<{
  isSystemAdmin: boolean;
  userRole?: string | null;
  userPermissions?: string[];
  userEmail: string;
  userInitial: string;
  isLight: boolean;
}>();

defineEmits<{
  "toggle-theme": [];
  logout: [];
  "open-command-palette": [];
  collapse: [];
  navigate: [];
}>();
</script>
