<template>
  <div class="h-[calc(100vh-3.5rem)] h-chrome-dvh bg-background flex flex-col">
    <!-- App-shell layout: the page height is capped at the viewport minus the
         AppLayout chrome offset (h-[calc(100vh-3.5rem)] — the same convention as
         PipelineEditorView/SchemaEditorView/CompositeEditorView), so the folder
         sidebar and the table column fill the remaining viewport height and
         scroll internally instead of the page scrolling the sidebar away next
         to a long table. The comment lives inside the root div so the template
         stays single-root (AppLayout's <Transition> requires an element root).
         When the onboarding banner or the mobile fixed header are present the
         chrome is taller than this offset and the page overflows into
         AppLayout's scroll area — accepted trade-off. -->
    <PageHeader :title="$t('views.PipelineListView.title')" :subtitle="$t('views.PipelineListView.subtitle')" class="shrink-0 px-6 pt-6 pb-6">
      <template #right>
        <div class="flex items-center gap-2">
          <div class="w-full sm:w-auto">
            <FilterBar
              :search="{ placeholder: $t('views.PipelineListView.search_pipelines') }"
              :search-value="search"
              @update:search="search = $event"
            />
          </div>
          <!-- FAR-3223: create a blank pipeline and open its editor. The header
               renders it in the loading, list-load-error and rows states; the
               empty state owns it only after a successful load with zero rows
               (`showEmptyStateCreate`), so exactly one
               `pipeline-list-new-pipeline` exists whenever the role may create.
               Never the old `invisible` class trick. -->
          <Button
            v-if="canCreatePipeline && !showEmptyStateCreate"
            type="button"
            :disabled="creating"
            data-testid="pipeline-list-new-pipeline"
            @click="createPipeline"
          >
            {{ creating ? $t('views.PipelineListView.creating') : $t('views.PipelineListView.new_pipeline') }}
          </Button>
        </div>
      </template>
    </PageHeader>

    <div class="flex flex-1 min-h-0">
      <!-- Folder sidebar -->
      <FolderTree
        :selected-folder-id="selectedFolderId"
        :pipeline-counts="folderPipelineCounts"
        @select-folder="onSelectFolder"
        @folders-changed="loadPipelines"
        @move-pipeline="onMovePipeline"
      />
      <div class="flex-1 page-wide min-w-0 overflow-y-auto overscroll-contain">
        <!-- Folder-list load failure. First child of the content column — never
             a flex sibling of the sidebar, which would squeeze it into a
             vertical column between the tree and the table. This is the <md
             owner of the folder-error live region (the FolderTree sidebar owns
             >=md), hence `gated`; the table keeps rendering underneath. The
             shared contract — single live region, non-dismissible, retry
             re-fetches — lives in FolderListError.vue. -->
        <FolderListError
          v-if="folderError"
          :message="$t('views.PipelineListView.failed_to_load_folders', { error: folderError })"
          :on-retry="loadFolders"
          gated
          class="mb-4"
          :data-testid="'pipeline-list-folder-error'"
        />
        <!-- FAR-3223: a failed blank-pipeline create is an inline banner, never
             the list-load `error` (which replaces the table) and never inside
             the loading branch. The retry re-runs the create. -->
        <ErrorAlert
          v-if="createError"
          :message="createError"
          :on-retry="createPipeline"
          :retryable="createRetryable"
          data-testid="pipeline-list-create-error"
          class="mb-4"
        />
        <!-- retry = re-drop / re-save the move; banner is dismissible, no separate loader -->
        <ErrorAlert
          v-if="moveError && !showMoveToFolder"
          :message="moveError"
          :retryable="false"
          :on-dismiss="() => (moveError = null)"
          :dismiss-label="$t('common.close')"
          :dismiss-icon="true"
          class="mb-4"
          role="alert"
          data-testid="pipeline-list-move-error"
        />
        <!-- A row-action failure (archive/unarchive/pause/resume) is an inline
             banner, never the list-load `error`: that ref drives the
             v-else-if below, so writing a failed toggle into it replaced the
             whole table with an error box and threw away the user's place in
             the list. The retry for these is the row action itself, so the
             banner offers dismiss only. -->
        <ErrorAlert
          v-if="actionError"
          :message="actionError"
          :retryable="false"
          :on-dismiss="() => (actionError = null)"
          :dismiss-label="$t('common.close')"
          :dismiss-icon="true"
          class="mb-4"
        />
        <!-- FAR-3647: archived pipelines are hidden by default (the list request
             carries no include_archived parameter). This is the only way back to
             them from the list page, so it sits above the loading/error/empty/
             table branches rather than inside the table branch — an empty or
             failed list must not strand the user with the toggle unreachable. -->
        <div class="mb-4 flex items-center">
          <Checkbox
            :model-value="showArchived"
            :label="$t('views.PipelineListView.show_archived')"
            wrapper-class="flex items-center gap-2 text-sm cursor-pointer"
            control-class="h-4 w-4 rounded border-input"
            data-testid="pipeline-list-show-archived"
            @update:model-value="onToggleShowArchived"
          />
        </div>
        <!-- FAR-3647: the list is one page (page_size 100) and the folder
             badges are derived from those loaded rows, so when the
             archived-inclusive response reports more rows than the page
             returned say so rather than presenting the counts as complete.
             Only surfaced in archived mode so the default list is unchanged.
             The aria-live wrapper is hoisted above the loading/error/empty/
             table branches, next to the Show archived toggle: the toggle
             triggers a refetch that flips `loading`, and a wrapper inside the
             content branch unmounted and remounted with the note already
             present, which defeats announcement. The note inside stays gated
             on archivedListTruncated (aria-live only, no role="status"). -->
        <div aria-live="polite" aria-atomic="true">
          <p
            v-if="archivedListTruncated"
            class="mb-2 text-xs text-muted-foreground"
            data-testid="pipeline-list-truncated-note"
          >
            {{ $t('views.PipelineListView.showing_first_loaded_of_total', { loaded: allPipelines.length, total: pipelinesResp.total }) }}
          </p>
        </div>
        <div v-if="loading || !foldersReady">
          <!-- Reserve the mobile folder-filter row and the breadcrumb row that the
               real content renders above the table, so the table does not drop
               (layout shift) when the skeleton is replaced by the loaded content. -->
          <div class="md:hidden mb-4" aria-hidden="true">
            <div class="h-9 w-full rounded-lg border border-input bg-muted animate-pulse" />
          </div>
          <div class="mb-4" aria-hidden="true">
            <div class="h-6 w-40 bg-muted rounded animate-pulse" />
          </div>
          <!-- STATE-3 (ux-conformance): the column count is known before the
               first row arrives, so the loading placeholder is the shared
               determinate TableSkeleton (8 columns / 6 rows, matching the real
               <th> row and row count) instead of a hand-rolled pulse table.
               `aria-hidden` keeps the loading placeholder out of the
               accessibility tree, as the bespoke placeholder was. -->
          <TableSkeleton :columns="8" :rows="6" aria-hidden="true" />
        </div>

        <ErrorAlert v-else-if="error" :message="error" :on-retry="loadPipelines" class="mb-6" />

        <EmptyState
          v-else-if="filteredPipelines.length === 0 && search"
          :title="$t('views.PipelineListView.no_pipelines_match_your_search')"
          :description="$t('views.PipelineListView.try_a_different_search_term')"
        />

        <EmptyState
          v-else-if="showEmptyStateCreate"
          :title="$t('views.PipelineListView.no_pipelines_yet')"
          :description="$t('views.PipelineListView.empty_description')"
        >
          <template #icon>
            <FileStack :size="48" class="mx-auto mb-4 text-muted-foreground/40" aria-hidden="true" />
          </template>
          <div class="flex items-center justify-center gap-3">
            <Button
              v-if="canCreatePipeline"
              type="button"
              :disabled="creating"
              data-testid="pipeline-list-new-pipeline"
              @click="createPipeline"
            >
              {{ creating ? $t('views.PipelineListView.creating') : $t('views.PipelineListView.new_pipeline') }}
            </Button>
            <Button severity="secondary" outlined as="router-link" to="/library" data-testid="pipeline-list-browse-library">
              {{ $t('views.PipelineListView.browse_library') }}
            </Button>
          </div>
        </EmptyState>

        <div v-else>
          <!-- Mobile folder filter — the FolderTree is hidden below md, so offer folder selection here -->
          <div v-if="foldersList.length > 0" class="md:hidden mb-4">
            <Select
  v-model="mobileFolderSelectValue"
  :aria-label="$t('views.PipelineListView.folders')"
  :placeholder="$t('views.PipelineListView.folders')"
  data-testid="pipeline-list-mobile-folder-select"
  class="w-full"
  :options="[{ value: '__all__', label: $t('views.PipelineListView.all_pipelines') }, ...[...foldersList].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base', numeric: true })).map(f => ({ value: f.id, label: f.name }))]"
  option-label="label"
  option-value="value"
>
  <template #option="{ option }">
    <span :data-value="option.value">{{ option.label }}</span>
  </template>
</Select>
          </div>
          <!-- Breadcrumb navigation -->
          <FolderBreadcrumbs
            v-if="selectedFolderId && selectedFolderName"
            class="mb-4"
            :root-label="$t('views.PipelineListView.all_pipelines')"
            root-testid="pipeline-list-breadcrumb-root"
            :current-label="selectedFolderName"
            :aria-label="$t('views.PipelineListView.folders')"
            @root-click="onSelectFolder(null)"
          />
          <h2 v-else class="mb-4 text-base font-semibold text-foreground">{{ $t('views.PipelineListView.all_pipelines') }}</h2>
          <!-- Table / Tree view -->
          <DataCard padding="none" class="rounded-lg border border-border overflow-hidden">
            <p id="pipeline-list-table-scroll-instructions" class="sr-only">
              {{ $t('views.PipelineListView.table_scroll_instructions') }}
            </p>
            <div class="relative">
              <div class="pointer-events-none absolute right-0 top-0 z-10 h-full w-8 bg-gradient-to-l from-background to-transparent sm:hidden" aria-hidden="true" />
              <!-- The scroll region is the shared CardTable primitive: it owns the
                   focusable viewport, so the shell class and the sr-only scroll
                   instruction attach to the scroll container itself. -->
              <CardTable
                class="table-wrapper focus-within:ring-2 focus-within:ring-ring focus-within:ring-inset"
                describedby="pipeline-list-table-scroll-instructions"
              >
              <table class="w-full min-w-max text-left text-sm">
              <thead>
                <tr>
                  <th class="table-header">{{ $t('views.PipelineListView.name') }}</th>
                  <th class="table-header">{{ $t('views.PipelineListView.description') }}</th>
                  <th class="table-header">{{ $t('views.PipelineListView.visibility') }}</th>
                  <th class="table-header">{{ $t('views.PipelineListView.last_run') }}</th>
                  <th class="table-header">{{ $t('views.PipelineListView.trigger') }}</th>
                  <th scope="col" class="table-header table-cell-numeric">{{ $t('views.PipelineListView.nodes') }}</th>
                  <th class="table-header">{{ $t('views.PipelineListView.created') }}</th>
                  <th class="table-header table-cell-numeric">{{ $t('views.PipelineListView.actions') }}</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-border">
                <template v-for="(row, i) in treeRows" :key="i">
                  <tr v-if="row.type === 'folder'" class="bg-muted/20 hover:bg-muted/30 transition-colors" data-testid="pipeline-tree-folder-row" @dragover.prevent @drop="onTableFolderDrop((row.data as FolderItem).id, $event)">
                    <td colspan="8" class="table-cell">
                      <button
                        type="button"
                        class="flex w-full items-center gap-2 text-sm font-medium text-foreground text-left"
                        @click="toggleFolder((row.data as FolderItem).id)"
                        :aria-expanded="isFolderExpanded((row.data as FolderItem).id)"
                        data-testid="pipeline-tree-folder-toggle"
                      >
                        <ChevronRight
                          :size="14"
                          :class="{ 'rotate-90': isFolderExpanded((row.data as FolderItem).id) }"
                          class="transition-transform shrink-0"
                          aria-hidden="true"
                        />
                        <Folder :size="14" class="shrink-0" aria-hidden="true" />
                        {{ (row.data as FolderItem).name }}
                        <span class="text-muted-foreground text-xs ml-2">{{ pipelineFolderCount.get((row.data as FolderItem).id) || 0 }} {{ $t('views.PipelineListView.pipelines') }}</span>
                      </button>
                    </td>
                  </tr>

                  <tr v-else-if="row.type === 'uncategorised-header'" class="bg-muted/20">
                    <td colspan="8" class="table-cell">
                      <span class="flex items-center gap-2 text-sm font-medium text-muted-foreground">
                        <FolderOpen :size="14" class="shrink-0" aria-hidden="true" />
                        {{ $t('views.PipelineListView.uncategorised') }}
                      </span>
                    </td>
                  </tr>

                  <tr
                    v-else-if="row.type === 'pipeline'"
                    class="transition-colors hover:bg-muted/30"
                    :class="{ 'bg-muted/10': isArchived(row.data as PipelineItem) }"
                    :data-testid="`pipeline-tree-row-${(row.data as PipelineItem).id}`"
                    :draggable="!isArchived(row.data as PipelineItem)"
                    @dragstart="onPipelineDragStart(row.data as PipelineItem, $event)"
                    @dragover="onPipelineDragOver(row.data as PipelineItem, $event)"
                    @drop="onPipelineDrop(row.data as PipelineItem, $event)"
                  >
                    <td class="table-cell" :style="{ paddingLeft: `${12 + row.depth * 16}px` }">
                      <span class="flex min-w-0 items-center gap-1.5">
                        <router-link
                          :to="`/pipelines/${(row.data as PipelineItem).id}/editor`"
                          class="min-w-0 truncate font-medium hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          :class="isArchived(row.data as PipelineItem) ? 'text-muted-foreground' : 'text-foreground'"
                          data-testid="pipeline-tree-link"
                        >{{ (row.data as PipelineItem).name }}</router-link>
                        <!-- FAR-3647: an archived row is only ever returned when the
                             Show archived toggle is on, and it renders with a muted
                             badge and row tint so it is never mistaken for an active
                             pipeline. It supersedes the Paused badge: an archived
                             pipeline is dormant regardless of its pause state, and
                             unarchiving lands it Paused (which then shows below). -->
                        <span
                          v-if="isArchived(row.data as PipelineItem)"
                          class="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
                          data-testid="pipeline-list-archived-badge"
                        >{{ $t('views.PipelineListView.archived') }}</span>
                        <!-- FAR-1530: Paused is a first-class visible state (unlike archived,
                             which hides the row) — badge it so a paused pipeline is never
                             mistaken for a running one. Mirrors the editor's Archived badge.
                             Help is reason-aware (a tripped breaker names the breaker) and is
                             mirrored into an sr-only node: `title` alone is hover-only, so it
                             reaches neither screen readers nor touch. Text colour is
                             --warning-text (WCAG AA), never text-warning. -->
                        <span
                          v-else-if="isPaused(row.data as PipelineItem)"
                          class="shrink-0 rounded bg-warning/20 px-1.5 py-0.5 text-[10px] font-medium text-warning-text"
                          data-testid="pipeline-list-paused-badge"
                          :title="pausedBadgeHelp(row.data as PipelineItem)"
                        >{{ $t('views.PipelineListView.paused') }}<span class="sr-only"> {{ pausedBadgeHelp(row.data as PipelineItem) }}</span></span>
                      </span>
                    </td>
                    <td class="table-cell">
                      <span v-if="(row.data as PipelineItem).description" class="text-muted-foreground truncate block max-w-xs">{{ (row.data as PipelineItem).description }}</span>
                      <span v-else class="text-muted-foreground italic">{{ $t('views.PipelineListView.no_description') }}</span>
                    </td>
                    <td class="table-cell">
                      <span class="badge text-xs" :class="(row.data as PipelineItem).visibility === 'org' ? 'badge-context-blue' : 'badge-context-purple'">
                        {{ (row.data as PipelineItem).visibility === 'org' ? $t('views.PipelineListView.visibility_org') : $t('views.PipelineListView.visibility_team') }}
                      </span>
                    </td>
                    <td class="table-cell">
                      <span class="text-muted-foreground block truncate max-w-[8rem]">{{ getLastRun((row.data as PipelineItem).id) || '\u2014' }}</span>
                    </td>
                    <td class="table-cell">
                      <span class="text-xs text-muted-foreground block truncate max-w-[7rem]">{{ getPipelineTrigger((row.data as PipelineItem).id) || '\u2014' }}</span>
                    </td>
                    <td class="table-cell-numeric">
                      <span class="text-muted-foreground tabular-nums">{{ (row.data as PipelineItem).node_count ?? 0 }}</span>
                    </td>
                    <td class="table-cell">
                      <span class="text-muted-foreground">{{ formatDate((row.data as PipelineItem).created_at) }}</span>
                    </td>
                    <td class="table-cell">
                      <div class="flex justify-end items-center gap-1">
                        <button type="button" class="rounded p-1 hover:bg-accent" :aria-label="$t('views.PipelineListView.pipeline_actions')" data-testid="pipeline-list-action-menu" @click.stop="openActionMenu($event, row.data as PipelineItem)">
                          <MoreVertical :size="14" aria-hidden="true" />
                        </button>
                      </div>
                    </td>
                  </tr>
                </template>
              </tbody>
              </table>
              </CardTable>
            </div>
          </DataCard>
        </div>

      </div>
    </div>

      <!-- Move to Folder dialog -->
      <FormDialog
        v-model:open="showMoveToFolder"
        :title="$t('views.PipelineListView.move_to_folder')"
        :confirm-text="$t('common.save')"
        :confirm-loading-text="$t('common.saving')"
        :loading="moving"
        cancel-test-id="pipeline-list-move-cancel"
        confirm-test-id="pipeline-list-move-save"
        @confirm="handleMoveToFolder"
      >
          <div class="space-y-3">
            <button type="button"
              v-for="f in [...foldersList].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base', numeric: true }))"
              :key="f.id"
              class="flex w-full items-center gap-2 rounded-lg border px-3 py-2 text-sm hover:bg-accent transition-colors text-left"
              :class="moveToFolderId === f.id ? 'border-primary bg-accent' : 'border-border'"
              data-testid="pipeline-list-move-folder-option"
              :aria-pressed="moveToFolderId === f.id"
              @click="moveToFolderId = f.id"
            >
              <Folder :size="14" class="shrink-0 text-muted-foreground" aria-hidden="true" />
              {{ f.name }}
            </button>
            <button type="button"
              class="flex w-full items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm hover:bg-accent transition-colors text-left"
              :class="moveToFolderId === null ? 'border-primary bg-accent' : ''"
              data-testid="pipeline-list-move-folder-none"
              :aria-pressed="moveToFolderId === null"
              @click="moveToFolderId = null"
            >
              <FolderOpen :size="14" class="shrink-0 text-muted-foreground" aria-hidden="true" />
              {{ $t('views.PipelineListView.no_folder') }}
            </button>
          </div>
          <!-- retry = click Save again; no separate loader -->
          <ErrorAlert v-if="moveError" :message="moveError" :retryable="false" class="mt-4" :compact="true" />
      </FormDialog>

      <!-- Rename dialog -->
      <FormDialog
        v-model:open="showRenameDialog"
        :title="$t('views.PipelineListView.rename_pipeline')"
        :confirm-text="$t('common.save')"
        :confirm-loading-text="$t('common.saving')"
        :loading="renaming"
        :confirm-disabled="!renameName.trim()"
        cancel-test-id="pipeline-list-rename-cancel"
        confirm-test-id="pipeline-list-rename-save"
        @confirm="handleRename"
      >
          <div class="space-y-4">
            <Field id="pipelinelistview-field-1" :label="$t('views.PipelineListView.name')">
              <Input
                v-model="renameName"
                class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm"
                :placeholder="$t('views.PipelineListView.pipeline_name_placeholder')"
                data-testid="pipeline-list-rename-name"
                @keyup.enter="handleRename"
              />
            </Field>
            <!-- retry = click Save again; no separate loader -->
            <ErrorAlert v-if="renameError" :message="renameError" :retryable="false" :compact="true" />
          </div>
      </FormDialog>

      <!-- Delete confirmation dialog -->
      <FormDialog
        v-model:open="showDeleteConfirm"
        :title="$t('views.PipelineListView.delete_pipeline')"
        :description="$t('views.PipelineListView.delete_confirm')"
        :confirm-text="$t('common.delete')"
        confirm-severity="danger"
        cancel-test-id="pipeline-list-delete-cancel"
        confirm-test-id="pipeline-list-delete-confirm"
        @confirm="handleDelete"
      >
          <!-- retry = click Delete again; no separate loader -->
          <ErrorAlert v-if="deleteError" :message="deleteError" :retryable="false" class="mb-4" :compact="true" />
      </FormDialog>

      <!-- The row-action menu is keyed by hand via `openActionMenu` below, which
           bumps `actionMenuKey` on every open. The `key` is load-bearing here:
           PrimeVue's Menu compiles its
           item click handler once (the `onClick` closure references the `onItemClick`
           method), and Vue reuses that cached handler across patches when the Menu
           vnode has no key. Re-resolving `actionMenuItems` (which happens the moment
           a row action button is clicked, because `actionMenuPipeline` flips) is then
           re-patched onto the SAME cached handler bound to the SAME Menu instance,
           whose `overlayVisible` was flipped false when the previous popup closed.
           The next native click on an item therefore calls `item.command()` and then
           `this.hide()` against an already-hidden overlay, so nothing was ever
           archived/renamed in previous staging runs. The key forces a fresh Menu
           (and handler) per open. See `frontend/tests/e2e/setup/row-menu.ts`. -->
      <!-- Custom item template: PrimeVue's default menuitem renders no `title`,
           so a DISABLED item (Resume while the spend circuit breaker is tripped)
           would give the user no reason for the block. Binding `item.tooltip` to
           the native title keeps the hover explanation on the disabled row.

           The item root MUST stay an `<a>`. PrimeVue 4.5.5's `Menu.onEnterKey`
           activates the keyboard-focused item by locating
           `a[data-pc-section="itemlink"]` inside the focused `li` and clicking
           it; when no such anchor exists it falls back to clicking the `li`,
           whose click handler lives on the descendant itemContent div (events
           never propagate downward), so Enter/Space silently no-ops. A
           `<button>` therefore kills the menu's list-focus -> arrows -> Enter
           keyboard model - do not "modernise" this element to a button. -->
      <Menu ref="actionMenuRef" :key="actionMenuKey" :model="actionMenuItems" popup>
        <template #item="{ item, label, props }">
          <a v-bind="props.action" :title="item.tooltip">
            <span v-bind="props.label">{{ label }}</span>
          </a>
        </template>
      </Menu>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch, nextTick } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import CardTable from '../components/ui/CardTable.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import DataCard from '../components/ui/DataCard.vue'
import Field from '../components/ui/Field.vue'
import FolderBreadcrumbs from '../components/ui/FolderBreadcrumbs.vue'
import Input from '../components/ui/Input.vue'
import TableSkeleton from '../components/shared/TableSkeleton.vue'
import FilterBar from '../components/shared/FilterBar.vue'
import FolderTree from '../components/pipelines/FolderTree.vue'
import FolderListError from '../components/pipelines/FolderListError.vue'
import { useDataFetch } from '../composables/useDataFetch'
import FormDialog from '../components/shared/FormDialog.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import { ChevronRight, Folder, FolderOpen, MoreVertical, FileStack } from '@lucide/vue'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import { invalidFolderListMessage, isFolderList, type FolderItem } from '../lib/api/folders'
import { createBlankPipeline } from '../lib/api/pipelines'
import { randomUuid } from '../lib/randomId'
import Button from 'primevue/button'
import Select from '../components/shared/AppSelect.vue'
import Menu from 'primevue/menu'
import { api } from '../lib/api/client'
import type { paths } from '../lib/api/schema'
import { useApi } from '../composables/useApi'
import { usePipelineEditorPermissions } from '../composables/usePipelineEditorPermissions'
import { useProductAnalytics } from '../composables/useProductAnalytics'
import { ANALYTICS_EVENTS } from '../composables/productAnalyticsEvents'
import { withTimeout } from '../lib/asyncUtils'
import { formatDateShort } from '../lib/formatDate'


interface PipelineItem {
  id: string
  organisation_id: string
  name: string
  description: string | null
  visibility: string
  created_at: string
  updated_at: string
  archived_at: string | null
  // FAR-1530: unified per-pipeline Paused execution state. `run_enabled=false`
  // means present + visible but non-executing; the reason names the first
  // cause ('operator' | 'circuit_breaker').
  run_enabled?: boolean
  run_disabled_reason?: string | null
  run_disabled_at?: string | null
  folder_id?: string | null
  trigger_type?: string
  node_count?: number
}

interface TriggerItem {
  id: string
  pipeline_id: string
  trigger_type: string
  active: boolean
}

interface PipelineListResponse {
  items: PipelineItem[]
  total: number
  page: number
  page_size: number
}

/** Query parameters for the pipelines list (typed from the generated schema). */
type PipelinesQuery = NonNullable<paths['/api/v1/pipelines']['get']['parameters']['query']>

/** Minimal run-list item shape used to resolve the Last-Run column. */
interface RunListItem {
  pipeline_id: string
  created_at: string
}

const router = useRouter()
const { t } = useI18n()
const { get, patch: patchUntyped } = useApi()
const { canCreatePipeline } = usePipelineEditorPermissions()
const { track } = useProductAnalytics()

// The legacy useApi `post` helper aborted every request after 30s; the typed
// client has no deadline of its own, so the archive/pause toggles keep the
// same bound and still surface an error if the request stalls.
const TOGGLE_REQUEST_TIMEOUT_MS = 30000

const selectedFolderId = ref<string | null>(null)

// FAR-3647: archived pipelines (archived_at set) are hidden by the API unless
// the list request opts in. The toggle defaults to OFF, which keeps the list
// request and every count byte-identical to before — include_archived is only
// sent when the user asks for archived rows.
const showArchived = ref(false)

function isArchived(p: PipelineItem): boolean {
  return Boolean(p.archived_at)
}

const { loading, error, data: pipelinesResp, load: loadPipelines } = useDataFetch<PipelineListResponse>(
  async () => {
    const params: PipelinesQuery = { page_size: 100 }
    if (selectedFolderId.value) {
      params.folder_id = selectedFolderId.value
    }
    if (showArchived.value) {
      params.include_archived = true
    }
    const response = await api.GET('/api/v1/pipelines', { params: { query: params } })
    return { data: response.data as unknown as PipelineListResponse | undefined, error: response.error }
  },
  { initialValue: { items: [] as PipelineItem[], total: 0, page: 1, page_size: 100 } },
)

const allPipelines = computed(() => pipelinesResp.value?.items ?? [])

// The list request is a single page (page_size 100) and the folder badges are
// derived client-side from those loaded rows, so when the archived-inclusive
// response reports more rows than the page returned the folder badges are
// partial. Surface that rather than presenting them as complete. Only in
// archived mode, so the default list is unchanged.
const archivedListTruncated = computed(
  () => showArchived.value && pipelinesResp.value.total > allPipelines.value.length,
)

const foldersList = ref<FolderItem[]>([])
const folderError = ref<string | null>(null)
// Archive/unarchive/pause/resume failures. Kept separate from the list-load
// `error` so a failed row action cannot blank the table (see the template).
const actionError = ref<string | null>(null)
const foldersReady = ref(false)

const triggerTypes = ref<Record<string, string>>({})
const lastRunDates = ref<Record<string, string>>({})

async function loadLastRunDates() {
  try {
    // The backend caps page_size at 100 (le=100); requesting more fails with
    // 422 — clamp to the cap instead of widening the backend limit.
    // Coverage window: only the newest 100 runs are inspected, so the Last-Run
    // column resolves for pipelines with a run inside that window; older
    // pipelines honestly show "—" (absence of data, not absence of runs).
    // `GET /api/v1/runs` declares no sort_by/sort_order and the list is always
    // newest-first (db.crud.run.list_runs orders by created_at DESC), so the
    // previously-sent sort parameters were silently ignored. They are dropped
    // because FAR-2957 now rejects an undeclared query parameter with a 422.
    const response = await api.GET('/api/v1/runs', { params: { query: { page_size: 100 } } })
    if (response.data) {
      const items = (response.data as { items: RunListItem[] }).items
      const map: Record<string, string> = {}
      for (const run of items) {
        if (run.pipeline_id && !map[run.pipeline_id]) {
          map[run.pipeline_id] = run.created_at
        }
      }
      lastRunDates.value = map
    }
  } catch {
    // last run dates are optional
  }
}

function getLastRun(pipelineId: string): string | undefined {
  const dateStr = lastRunDates.value[pipelineId]
  if (!dateStr) return undefined
  return formatDate(dateStr)
}

async function loadTriggers() {
  try {
    // page_size is clamped to the backend maximum (le=100) — larger values 422.
    // Coverage window: only the newest 100 triggers are inspected, so the
    // Trigger column resolves for pipelines with a trigger inside that window;
    // older pipelines honestly show "—" (absence of data, not absence of triggers).
    const response = await api.GET('/api/v1/triggers', { params: { query: { page_size: 100 } } })
    if (response.data) {
      const items = (response.data as { items: TriggerItem[] }).items
      const map: Record<string, string> = {}
      for (const t of items) {
        if (!map[t.pipeline_id]) {
          map[t.pipeline_id] = t.trigger_type
        }
      }
      triggerTypes.value = map
    }
  } catch {
    // triggers are optional — column shows '—' if unavailable
  }
}

function getPipelineTrigger(pipelineId: string): string | undefined {
  return triggerTypes.value[pipelineId]
}

watch(allPipelines, () => {
  void loadTriggers()
  void loadLastRunDates()
}, { immediate: true })

watch(selectedFolderId, () => {
  void loadTriggers()
  void loadLastRunDates()
})
const totalPipelineCount = ref(0)
const folderPipelineCounts = computed(() => {
  const counts: Record<string, number> = {}
  for (const p of allPipelines.value) {
    // FAR-3647: the folder badges are ACTIVE counts. Archived rows never
    // inflate them; with the toggle off the API never returns an archived row
    // anyway, so this only bites when the user asked for archived rows.
    if (showArchived.value && isArchived(p)) continue
    if (p.folder_id) {
      counts[p.folder_id] = (counts[p.folder_id] || 0) + 1
    }
  }
  counts.__all__ = totalPipelineCount.value
  return counts
})

async function loadTotalCount() {
  try {
    // The All-pipelines badge is the server total (page_size 1). In archived
    // mode it must match the scope of the archived-inclusive list beside it —
    // never a silently active-only figure next to archived rows.
    const query: PipelinesQuery = { page_size: 1 }
    if (showArchived.value) {
      query.include_archived = true
    }
    const response = await api.GET('/api/v1/pipelines', { params: { query } })
    if (response.data) {
      totalPipelineCount.value = (response.data as { total?: number }).total ?? 0
    }
  } catch {
    // optional
  }
}

async function loadFolders() {
  folderError.value = null
  try {
    const response = await get<FolderItem[]>('/api/v1/pipeline-folders')
    // Guard before assigning: `get<FolderItem[]>` is an unchecked cast and
    // useApi returns `undefined as T` on a 204, while foldersList is
    // dereferenced (foldersList.length / spread iteration / f.id / f.name) on
    // every render — a non-array would crash the view. Do NOT coerce to []:
    // that would hide a real contract violation behind an empty list.
    if (!isFolderList(response)) {
      console.error(invalidFolderListMessage('/api/v1/pipeline-folders', response))
      folderError.value = t('views.PipelineListView.invalid_folder_list_response')
      return
    }
    foldersList.value = response
  } catch (e) {
    folderError.value = formatApiError(e)
    console.warn('Failed to load folders', e)
  } finally {
    foldersReady.value = true
  }
}

const folderNameMap = computed(() => {
  const map = new Map<string, string>()
  for (const f of foldersList.value) {
    map.set(f.id, f.name)
  }
  return map
})

const selectedFolderName = computed(() => {
  if (!selectedFolderId.value) return ''
  return folderNameMap.value.get(selectedFolderId.value) || ''
})

const mobileFolderSelectValue = computed<string>({
  get: () => selectedFolderId.value ?? '__all__',
  set: (val: string) => onSelectFolder(val === '__all__' ? null : val),
})

function onPipelineDragStart(pipeline: PipelineItem, event: DragEvent) {
  event.dataTransfer?.setData('text/plain', pipeline.id)
  event.dataTransfer!.effectAllowed = 'move'
}

function onTableFolderDrop(folderId: string, event: DragEvent) {
  const pipelineId = event.dataTransfer?.getData('text/plain')
  if (pipelineId) {
    void onMovePipeline({ pipelineId, folderId })
  }
}

// FAR-3647: an archived row is not a drop target — drag-move is off for
// archived rows, so dragging an active pipeline onto one does nothing.
// dragover only prevents default (permits the drop) on an active row.
function onPipelineDragOver(targetPipeline: PipelineItem, event: DragEvent) {
  if (isArchived(targetPipeline)) return
  event.preventDefault()
}

function onPipelineDrop(targetPipeline: PipelineItem, event: DragEvent) {
  if (isArchived(targetPipeline)) return
  const pipelineId = event.dataTransfer?.getData('text/plain')
  if (pipelineId && pipelineId !== targetPipeline.id) {
    void onMovePipeline({ pipelineId, folderId: targetPipeline.folder_id ?? null })
  }
}

async function onMovePipeline(ev: { pipelineId: string; folderId: string | null }) {
  if (moving.value) return
  const pipeline = allPipelines.value.find(p => p.id === ev.pipelineId)
  if (!pipeline) return
  if ((pipeline.folder_id ?? null) === ev.folderId) return
  moveTarget.value = pipeline
  moveToFolderId.value = ev.folderId
  moveError.value = null
  await handleMoveToFolder()
}

function onSelectFolder(folderId: string | null) {
  selectedFolderId.value = folderId
  void loadPipelines()
  void loadFolders()
  void loadTotalCount()
}

function onToggleShowArchived(next: boolean) {
  showArchived.value = next
  // Re-issue the list (and the All-pipelines total badge) under the new
  // include_archived scope, keeping the current folder filter. The folder list
  // itself does not change with the toggle.
  void loadPipelines()
  void loadTotalCount()
}

// Move to folder state
const showMoveToFolder = ref(false)
const moveTarget = ref<PipelineItem | null>(null)
const moveToFolderId = ref<string | null>(null)
const moving = ref(false)
const moveError = ref<string | null>(null)
const showRenameDialog = ref(false)
const renameTarget = ref<PipelineItem | null>(null)
const renameName = ref('')
const renameError = ref<string | null>(null)
const renaming = ref(false)
const showDeleteConfirm = ref(false)
const deleteTarget = ref<PipelineItem | null>(null)
const deleteError = ref<string | null>(null)

// FormDialog (PrimeVue Dialog) owns focus, mask and Escape for all three
// dialogs, so there is no bespoke focus-trap or keydown handler here.
function closeMoveToFolder() { showMoveToFolder.value = false }
function closeRename() { showRenameDialog.value = false }
function closeDelete() { showDeleteConfirm.value = false }

const search = ref('')

// FAR-3223: "New Pipeline" creates a blank pipeline and opens its editor; the
// empty state's separate "Browse Library" action stays the unfiltered /library
// route. The header and empty-state create buttons are complements (see
// `showEmptyStateCreate`): the empty state owns the create action only when the
// list loaded successfully with zero rows; the header renders it in every other
// state (loading, list-load error, rows), so exactly one
// `pipeline-list-new-pipeline` element exists whenever the role may create — and
// none when it may not.
const creating = ref(false)
const createError = ref<string | null>(null)
// FAR-3291: one Idempotency-Key per user create action. The inline manual
// retry reuses it to replay a create that may have committed before the
// response was lost; the automatic numbered-name retry reuses it because the
// failed attempt's transaction rolled back, leaving the key free. A successful
// create, and a terminal (non-retryable) failure, clear it so the next user
// action mints a fresh key.
const pendingCreateKey = ref<string | null>(null)
// Whether the create-failure banner offers a retry. A transient failure can be
// retried; an exhausted name-conflict run cannot (the same names are taken), so
// it hides the control rather than inviting a futile click.
const createRetryable = ref(true)
const CREATE_NAME_ATTEMPTS = 5

const showEmptyStateCreate = computed(
  () =>
    !loading.value &&
    !error.value &&
    foldersReady.value &&
    allPipelines.value.length === 0 &&
    !search.value,
)

function isConflict(err: unknown): boolean {
  // FAR-3290: only the named name-collision 409 retries with a numbered name.
  // Any other 409 (a generic integrity conflict) is surfaced on the first
  // attempt instead of burning the retry budget.
  const problem = err as { status?: number; code?: string } | undefined
  return problem?.status === 409 && problem.code === 'pipeline_name_conflict'
}

function acquireCreateKey(): string {
  if (pendingCreateKey.value === null) pendingCreateKey.value = randomUuid()
  return pendingCreateKey.value
}

interface CreateAttemptOutcome {
  id: string | null
  error: unknown
  conflicted: boolean
}

async function createBlankPipelineWithRetry(idempotencyKey: string): Promise<CreateAttemptOutcome> {
  // The POST loop only creates. Navigation happens afterwards, so a failed
  // push is reported as "created but not opened" rather than a create failure
  // that would invite a retry and a duplicate pipeline.
  let attempt = 1
  for (;;) {
    const name = attempt === 1
      ? t('views.PipelineListView.untitled_pipeline')
      : t('views.PipelineListView.untitled_pipeline_numbered', { n: attempt })
    // Shared blank-pipeline body (createBlankPipeline), filed into the folder
    // the empty state is scoped to. Bounded like the row-action toggles so a
    // stalled create surfaces an error.
    const { data, error: err } = await withTimeout(
      createBlankPipeline(name, {
        folderId: selectedFolderId.value ?? null,
        idempotencyKey,
      }),
      TOGGLE_REQUEST_TIMEOUT_MS,
      'Create pipeline',
    )
    if (data?.id) return { id: data.id, error: null, conflicted: false }
    // A name collision is expected (another "Untitled pipeline" exists) and
    // retries with the next numbered name. Any other failure is surfaced,
    // never navigated past.
    const conflicted = isConflict(err)
    if (!conflicted || attempt === CREATE_NAME_ATTEMPTS) {
      return { id: null, error: err, conflicted }
    }
    attempt += 1
  }
}

async function createPipeline() {
  if (creating.value || !canCreatePipeline.value) return
  const idempotencyKey = acquireCreateKey()
  creating.value = true
  createError.value = null
  createRetryable.value = true
  let outcome: CreateAttemptOutcome
  try {
    outcome = await createBlankPipelineWithRetry(idempotencyKey)
  } catch (e: unknown) {
    createError.value = t('views.PipelineListView.create_failed', { error: formatApiError(e) })
    return
  } finally {
    creating.value = false
  }
  if (outcome.id === null) {
    createError.value = t('views.PipelineListView.create_failed', { error: formatApiError(outcome.error) })
    createRetryable.value = !outcome.conflicted
    // An exhausted name-conflict run is terminal, so the next user action
    // starts fresh; a retryable failure keeps the key for the manual retry.
    if (outcome.conflicted) pendingCreateKey.value = null
    return
  }
  pendingCreateKey.value = null
  const createdId = outcome.id
  // FAR-3292: pipelines created from this primary CTA were missing from the
  // `pipeline_created` metric. Mirror the onboarding blank-pipeline path:
  // emit AFTER the POST succeeds (never on a failed create or a denied role,
  // both of which return above) and BEFORE navigating, so the event is
  // attributed even when the navigation itself fails. The loop retries name
  // conflicts, so emitting inside it would double-count a retried create.
  track(ANALYTICS_EVENTS.PIPELINE_CREATED, { pipeline_id: createdId })
  try {
    await router.push(`/pipelines/${createdId}/editor`)
  } catch (e) {
    // The pipeline exists; say so and do not offer a retry that would create
    // another one. Reload the list so the new row is visible.
    createError.value = t('views.PipelineListView.open_failed', { error: formatApiError(e) })
    createRetryable.value = false
    pendingCreateKey.value = null
    await loadPipelines()
  }
}

const FOLDERS_STORAGE_KEY = 'modulo.pipelines.expandedFolders'

function loadExpandedFolders(): Set<string> {
  try {
    const raw = localStorage.getItem(FOLDERS_STORAGE_KEY)
    if (raw) return new Set(JSON.parse(raw))
  } catch {}
  return new Set()
}

function persistExpandedFolders() {
  try {
    localStorage.setItem(FOLDERS_STORAGE_KEY, JSON.stringify([...expandedFolders.value]))
  } catch {}
}

const expandedFolders = ref<Set<string>>(loadExpandedFolders())

interface TreeRow {
  type: 'folder' | 'pipeline' | 'uncategorised-header'
  depth: number
  data: PipelineItem | FolderItem | null
}

function toggleFolder(folderId: string) {
  const next = new Set(expandedFolders.value)
  if (next.has(folderId)) {
    next.delete(folderId)
  } else {
    next.add(folderId)
  }
  expandedFolders.value = next
  persistExpandedFolders()
}

function isFolderExpanded(folderId: string): boolean {
  return expandedFolders.value.has(folderId) || folderId === selectedFolderId.value
}

// The displayed folder-row count stays an ACTIVE count in archived mode:
// archived rows never inflate it (toggle off already means the API returned
// none, so this is a no-op there).
const pipelineFolderCount = computed(() => {
  const count = new Map<string, number>()
  for (const p of filteredPipelines.value) {
    if (showArchived.value && isArchived(p)) continue
    if (p.folder_id) {
      count.set(p.folder_id, (count.get(p.folder_id) || 0) + 1)
    }
  }
  return count
})

const treeRows = computed<TreeRow[]>(() => {
  const rows: TreeRow[] = []
  const sortedFolders = [...foldersList.value].sort((a, b) => a.name.localeCompare(b.name))

  for (const folder of sortedFolders) {
    // A folder renders when it holds ANY row in the current view — including
    // archived rows when the toggle is on — even when its active count (the
    // displayed badge) is zero. Gating on the active count would hide an
    // archived-only folder and make its archived rows unreachable.
    const folderPipelines = filteredPipelines.value
      .filter(p => p.folder_id === folder.id)
      .sort((a, b) => a.name.localeCompare(b.name))
    if (folderPipelines.length === 0) continue

    rows.push({ type: 'folder', depth: 0, data: folder })

    if (isFolderExpanded(folder.id)) {
      for (const p of folderPipelines) {
        rows.push({ type: 'pipeline', depth: 1, data: p })
      }
    }
  }

  const uncategorised = filteredPipelines.value
    .filter(p => !p.folder_id || !folderNameMap.value.has(p.folder_id))
    .sort((a, b) => a.name.localeCompare(b.name))

  if (uncategorised.length > 0) {
    rows.push({ type: 'uncategorised-header', depth: 0, data: null })
    for (const p of uncategorised) {
      rows.push({ type: 'pipeline', depth: 1, data: p })
    }
  }

  return rows
})

const filteredPipelines = computed(() => {
  const q = search.value.toLowerCase().trim()
  if (!q) return allPipelines.value
  return allPipelines.value.filter(p =>
    p.name.toLowerCase().includes(q) ||
    (p.description?.toLowerCase() ?? '').includes(q)
  )
})

function formatDate(dateStr: string): string {
  const d = new Date(dateStr)
  if (Number.isNaN(d.getTime())) return dateStr
  return formatDateShort(d)
}

const actionMenuRef = ref<InstanceType<typeof Menu> | null>(null)
const actionMenuPipeline = ref<PipelineItem | null>(null)
// A monotonically increasing key for the row-action `<Menu>`. Bumping it on every
// open remounts the Menu with a FRESH item-click handler: PrimeVue's Menu caches
// its `onClick` closure, so re-patching a reused instance would leave the handler
// observing a stale `overlayVisible`/target pair and the command would no-op (see
// the template comment on the keyed `<Menu>`). Reopening with the SAME key across
// routes is fine — this is only about not reusing a Menu instance whose overlay
// state machine has already been through a close.
const actionMenuKey = ref(0)
// `tooltip` is a PrimeVue MenuItem passthrough field consumed by the Menu's
// `#item` template below (MenuItem allows arbitrary keys); it renders as the
// native `title` so a disabled item still explains WHY it cannot be clicked.
interface ActionMenuItem {
  label: string
  command?: () => void
  disabled?: boolean
  tooltip?: string
  class?: string
}
const actionMenuItems = computed<ActionMenuItem[]>(() => {
  const p = actionMenuPipeline.value
  if (!p) return []
  // FAR-3647: an archived pipeline is dormant. The only actions that make
  // sense on an archived row are opening it (the editor still loads) and
  // unarchiving it (the same permission-gated endpoint as before). Rename,
  // Archive, Pause/Resume, Move to folder and Delete stay hidden until the
  // pipeline is active again.
  if (isArchived(p)) {
    return [
      { label: t('views.PipelineListView.open_in_editor'), command: () => router.push(`/pipelines/${p.id}/editor`) },
      { label: t('views.PipelineListView.unarchive'), command: () => handleUnarchive(p) },
    ]
  }
  const circuitBreakerBlocked = p.run_enabled === false && p.run_disabled_reason === 'circuit_breaker'
  return [
    { label: t('views.PipelineListView.runs'), command: () => router.push({ name: 'runs-list', query: { pipeline_id: p.id } }) },
    {
      label: t('views.PipelineListView.run_as_variant'),
      command: () => router.push({ path: '/variants/compare', query: { pipeline_id: p.id } }),
    },
    { label: t('views.PipelineListView.rename'), command: () => openRename(p) },
    { label: t('views.PipelineListView.archive'), command: () => handleArchive(p) },
    ...(p.run_enabled === false
      ? [{
          label: t('views.PipelineListView.resume'),
          command: () => handleResume(p),
          // A tripped spend circuit breaker can only be reset by an org admin,
          // so a resume would be refused 409 — block it and say why.
          disabled: circuitBreakerBlocked,
          ...(circuitBreakerBlocked ? { tooltip: t('views.PipelineListView.resume_blocked_circuit_breaker') } : {}),
        }]
      : [{ label: t('views.PipelineListView.pause'), command: () => handlePause(p) }]),
    { label: t('views.PipelineListView.move_to_folder'), command: () => openMoveToFolder(p) },
    // Deletion is guarded by the pipeline.delete RBAC permission, not a plan
    // feature: the flag that once hid this row was retired (FAR-2663).
    { label: t('common.delete'), class: 'text-destructive', command: () => openDelete(p) },
  ]
})

async function openActionMenu(event: MouseEvent, p: PipelineItem) {
  // Remount the Menu so the item-click handler observes the freshly-opened
  // overlay (and the new `actionMenuItems`), never a cached/closed one. The
  // remount is asynchronous, so toggle only AFTER the key change has flushed —
  // toggling the old instance here would be thrown away when it unmounts and
  // the fresh instance would mount closed (the menu never opens). The anchor
  // is captured before the await because `event.currentTarget` is nulled once
  // the handler yields; pass it to `toggle(event, target)` explicitly.
  const target = event.currentTarget as HTMLElement
  actionMenuPipeline.value = p
  actionMenuKey.value += 1
  await nextTick()
  actionMenuRef.value?.toggle(event, target)
}

function openRename(p: PipelineItem) {
  renameTarget.value = p
  renameName.value = p.name
  renameError.value = null
  showRenameDialog.value = true
}

function openMoveToFolder(p: PipelineItem) {
  moveTarget.value = p
  moveToFolderId.value = p.folder_id ?? null
  moveError.value = null
  showMoveToFolder.value = true
}

async function handleMoveToFolder() {
  if (!moveTarget.value) return
  moving.value = true
  moveError.value = null
  const targetId = moveTarget.value.id
  try {
    const folderId = moveToFolderId.value ?? null
    await patchUntyped(`/api/v1/pipelines/${targetId}/folder`, {
      folder_id: folderId,
    })
    closeMoveToFolder()
    moveTarget.value = null
    await loadPipelines()
    await loadFolders()
    await loadTotalCount()
  } catch (e: unknown) {
    moveError.value = formatApiError(e)
  } finally {
    moving.value = false
  }
}

async function handleRename() {
  if (!renameTarget.value || !renameName.value.trim()) return
  renaming.value = true
  renameError.value = null
  try {
    await api.PATCH('/api/v1/pipelines/{pipeline_id}', {
      params: { path: { pipeline_id: renameTarget.value.id } },
      body: { name: renameName.value.trim() },
    })
    closeRename()
    await loadPipelines()
  } catch (e: unknown) {
    renameError.value = formatApiError(e)
  } finally {
    renaming.value = false
  }
}

async function handleArchive(p: PipelineItem) {
  actionError.value = null
  try {
    throwOnError(await withTimeout(api.POST('/api/v1/pipelines/{pipeline_id}/archive', {
      params: { path: { pipeline_id: p.id } },
    }), TOGGLE_REQUEST_TIMEOUT_MS, 'Archive pipeline'))
    await loadPipelines()
  } catch (e) {
    actionError.value = formatApiError(e)
  }
}

// FAR-3647: unarchive returns the pipeline in its new state — archived_at
// cleared and Paused (run_enabled=false), because the backend lands an
// unarchived pipeline paused so a dormant pipeline never surprise-fires.
// Overlay that returned row on the reloaded list so the row renders Paused
// from the response the action produced, even if the list read raced it.
function applyReturnedPipeline(returned: Partial<PipelineItem> & { id: string }) {
  const current = pipelinesResp.value
  pipelinesResp.value = {
    ...current,
    items: current.items.map((item): PipelineItem => (item.id === returned.id ? { ...item, ...returned } : item)),
  }
}

async function handleUnarchive(p: PipelineItem) {
  actionError.value = null
  try {
    const returned = throwOnError(await withTimeout(api.POST('/api/v1/pipelines/{pipeline_id}/unarchive', {
      params: { path: { pipeline_id: p.id } },
    }), TOGGLE_REQUEST_TIMEOUT_MS, 'Unarchive pipeline'))
    await loadPipelines()
    if (returned?.id) {
      applyReturnedPipeline(returned)
    }
  } catch (e) {
    actionError.value = formatApiError(e)
  }
}

// FAR-1530: Paused = present and visible, but no runs (manual + triggers
// blocked) — distinct from `archived_at`, which hides the row entirely.
function isPaused(p: PipelineItem): boolean {
  return p.run_enabled === false
}

// FAR-1530: the badge help must be reason-aware. A generic "paused until
// resumed" is wrong for a breaker trip - that pause cannot be cleared by the
// reader, only by an org admin resetting the breaker - so name it.
function pausedBadgeHelp(p: PipelineItem): string {
  return p.run_disabled_reason === 'circuit_breaker'
    ? t('views.PipelineListView.paused_badge_help_circuit_breaker')
    : t('views.PipelineListView.paused_badge_help')
}

async function handlePause(p: PipelineItem) {
  actionError.value = null
  try {
    throwOnError(await withTimeout(api.POST('/api/v1/pipelines/{pipeline_id}/pause', {
      params: { path: { pipeline_id: p.id } },
    }), TOGGLE_REQUEST_TIMEOUT_MS, 'Pause pipeline'))
    await loadPipelines()
  } catch (e) {
    actionError.value = formatApiError(e)
  }
}

async function handleResume(p: PipelineItem) {
  actionError.value = null
  try {
    throwOnError(await withTimeout(api.POST('/api/v1/pipelines/{pipeline_id}/resume', {
      params: { path: { pipeline_id: p.id } },
    }), TOGGLE_REQUEST_TIMEOUT_MS, 'Resume pipeline'))
    await loadPipelines()
  } catch (e) {
    actionError.value = formatApiError(e)
  }
}

function openDelete(p: PipelineItem) {
  deleteTarget.value = p
  deleteError.value = null
  showDeleteConfirm.value = true
}

async function handleDelete() {
  if (!deleteTarget.value) return
  deleteError.value = null
  try {
    await api.DELETE('/api/v1/pipelines/{pipeline_id}', {
      params: { path: { pipeline_id: deleteTarget.value.id } },
    })
    closeDelete()
    deleteTarget.value = null
    router.push('/pipelines')
    await loadPipelines()
  } catch (e: unknown) {
    deleteError.value = formatApiError(e)
  }
}

onMounted(() => {
  void loadFolders()
  void loadTotalCount()
})
</script>
