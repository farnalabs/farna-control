<template>
  <div class="space-y-4" data-testid="agent-mcp-editor">
    <BaseCard padding="sm">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentMcpEditor.add_title') }}</h3>
      <p class="mt-1 text-xs text-muted-foreground">{{ t('components.agents.AgentMcpEditor.add_help') }}</p>
      <div class="mt-3 grid gap-3 sm:grid-cols-2">
        <div>
          <label for="agent-mcp-server" class="mb-1 block text-xs font-medium">{{ t('components.agents.AgentMcpEditor.server') }}</label>
          <AppSelect
            :model-value="serverId"
            input-id="agent-mcp-server"
            :aria-label="t('components.agents.AgentMcpEditor.server')"
            :options="serverOptions"
            option-label="label"
            option-value="value"
            class="w-full"
            data-testid="agent-mcp-editor-server"
            @update:model-value="onServerSelect"
          />
        </div>
        <div>
          <p class="mb-1 text-xs font-medium">{{ t('components.agents.AgentMcpEditor.pinned_tools') }}</p>
          <p v-if="selectedServer" class="break-all font-mono text-xs text-muted-foreground" data-testid="agent-mcp-editor-pin-display">
            {{ selectedServer.tools_hash || t('components.agents.AgentMcpEditor.no_hash') }}
          </p>
          <p v-else class="text-xs text-muted-foreground">{{ t('components.agents.AgentMcpEditor.select_server_hint') }}</p>
        </div>
      </div>
      <div v-if="selectedToolNames.length > 0" class="mt-3">
        <p class="mb-1 text-xs font-medium">{{ t('components.agents.AgentMcpEditor.allowed_tools') }}</p>
        <div class="flex flex-wrap gap-2">
          <Checkbox
            v-for="tool in selectedToolNames"
            :key="tool"
            :model-value="allowedTools.includes(tool)"
            :data-testid="`agent-mcp-editor-tool-${tool}`"
            @update:model-value="toggleTool(tool, $event)"
          >
            <span class="font-mono text-xs">{{ tool }}</span>
          </Checkbox>
        </div>
      </div>
      <p v-if="error" class="mt-2 text-xs text-destructive" role="alert" data-testid="agent-mcp-editor-error">{{ error }}</p>
      <div class="mt-3 flex flex-wrap items-center gap-2">
        <Button type="button" size="sm" :disabled="!serverId" data-testid="agent-mcp-editor-add" @click="addServer">
          {{ t('components.agents.AgentMcpEditor.add_button') }}
        </Button>
        <span class="text-xs text-muted-foreground">{{ t('components.agents.AgentMcpEditor.approved_only_help') }}</span>
      </div>
    </BaseCard>

    <div v-if="inherited.length > 0">
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentMcpEditor.inherited_title') }}</h3>
      <ul class="mt-2 space-y-2" data-testid="agent-mcp-editor-inherited-list">
        <li v-for="entry in inherited" :key="entry.mcpServerId" class="rounded border border-dashed border-border p-2 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ t('components.agents.AgentMcpEditor.origin_inherited') }}</span>
              <span class="font-medium">{{ serverName(entry.mcpServerId) }}</span>
              <span class="break-all font-mono text-muted-foreground">{{ safePreview(entry.mcpServerId) }}</span>
              <span v-if="entry.transport" class="rounded bg-muted px-1.5 py-0.5">{{ entry.transport }}</span>
              <span
                v-if="serverStatus(entry.mcpServerId)"
                class="rounded border border-border px-1.5 py-0.5"
                :data-testid="`agent-mcp-editor-status-${entry.mcpServerId}`"
              >
                {{ serverStatus(entry.mcpServerId) }}
              </span>
            </div>
            <div class="flex flex-wrap gap-1.5">
              <Button
                type="button"
                size="xs"
                variant="secondary"
                data-testid="agent-mcp-editor-repin-inherited"
                :aria-label="t('components.agents.AgentMcpEditor.repin_label', { server: serverName(entry.mcpServerId) })"
                @click="repinInherited(entry)"
              >
                {{ t('components.agents.AgentMcpEditor.repin_action') }}
              </Button>
              <Button
                type="button"
                size="xs"
                variant="danger-text"
                data-testid="agent-mcp-editor-remove-inherited"
                :aria-label="t('components.agents.AgentMcpEditor.remove_inherited_label', { server: serverName(entry.mcpServerId) })"
                @click="removeInherited(entry)"
              >
                {{ t('components.agents.AgentMcpEditor.remove_action') }}
              </Button>
            </div>
          </div>
          <p v-if="entry.toolsHash" class="mt-1 break-all font-mono text-muted-foreground">
            {{ t('components.agents.AgentMcpEditor.tools_hash', { hash: safePreview(entry.toolsHash) }) }}
          </p>
          <p v-if="serverToolsChanged(entry)" class="mt-1 text-xs text-destructive" data-testid="agent-mcp-editor-tools-changed">
            {{ t('components.agents.AgentMcpEditor.tools_changed_warning', { hash: safePreview(serverToolsHash(entry)) }) }}
          </p>
          <p v-if="entry.allowedTools && entry.allowedTools.length > 0" class="mt-1 text-muted-foreground">
            {{ t('components.agents.AgentMcpEditor.allowed_tools_display', { tools: safePreview(entry.allowedTools.join(', ')) }) }}
          </p>
          <div v-if="repinToolNames(entry).length > 0" class="mt-2" data-testid="agent-mcp-editor-repin-tools">
            <p class="mb-1 text-xs font-medium">{{ t('components.agents.AgentMcpEditor.repin_tools_label') }}</p>
            <div class="flex flex-wrap gap-2">
              <Checkbox
                v-for="tool in repinToolNames(entry)"
                :key="tool"
                :model-value="repinToolsFor(entry).includes(tool)"
                :data-testid="`agent-mcp-editor-repin-tool-${entry.mcpServerId}-${tool}`"
                @update:model-value="toggleRepinTool(entry, tool, $event)"
              >
                <span class="font-mono text-xs">{{ tool }}</span>
              </Checkbox>
            </div>
          </div>
        </li>
      </ul>
    </div>

    <div>
      <h3 class="text-sm font-semibold">{{ t('components.agents.AgentMcpEditor.local_title') }}</h3>
      <ul v-if="modelValue.length > 0" class="mt-2 space-y-2" data-testid="agent-mcp-editor-local-list">
        <li v-for="(op, index) in modelValue" :key="`${op.mcp_server_id}-${index}`" class="rounded border border-border p-2 text-xs">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded bg-muted px-1.5 py-0.5 font-medium">{{ modeLabel(op.mode) }}</span>
              <span class="font-medium">{{ serverName(op.mcp_server_id) }}</span>
              <span class="break-all font-mono text-muted-foreground">{{ safePreview(op.mcp_server_id) }}</span>
              <span v-if="serverStatus(op.mcp_server_id)" class="rounded border border-border px-1.5 py-0.5">
                {{ serverStatus(op.mcp_server_id) }}
              </span>
            </div>
            <Button
              type="button"
              size="xs"
              variant="danger-text"
              data-testid="agent-mcp-editor-remove-local"
              :aria-label="t('components.agents.AgentMcpEditor.remove_local_label', { server: serverName(op.mcp_server_id) })"
              @click="removeRow(index)"
            >
              {{ t('components.agents.AgentMcpEditor.remove_action') }}
            </Button>
          </div>
          <p v-if="op.mode !== 'remove' && op.tools_hash" class="mt-1 break-all font-mono text-muted-foreground">
            {{ t('components.agents.AgentMcpEditor.tools_hash', { hash: safePreview(op.tools_hash) }) }}
          </p>
          <p v-if="op.mode !== 'remove' && op.allowed_tools && op.allowed_tools.length > 0" class="mt-1 text-muted-foreground">
            {{ t('components.agents.AgentMcpEditor.allowed_tools_display', { tools: safePreview(op.allowed_tools.join(', ')) }) }}
          </p>
        </li>
      </ul>
      <p v-else class="mt-1 text-xs text-muted-foreground" data-testid="agent-mcp-editor-local-empty">
        {{ t('components.agents.AgentMcpEditor.local_empty') }}
      </p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import BaseCard from '../ui/BaseCard.vue'
import Button from '../ui/Button.vue'
import Checkbox from '../ui/Checkbox.vue'
import { useAgentDisplay } from '../../composables/useAgentDisplay'
import type { AgentMcpOperation } from '../../composables/useAgentResources'
import type { ResolvedMcpServerEntry } from '../../composables/useAgentInheritance'

interface McpServerLite {
  id: string
  name: string
  transport: string
  approval_status: string
  tools_hash?: string | null
  tools_json?: Array<Record<string, unknown>>
}

const props = withDefaults(defineProps<{
  modelValue?: AgentMcpOperation[]
  inherited?: ResolvedMcpServerEntry[]
  servers?: McpServerLite[]
}>(), {
  modelValue: () => [],
  inherited: () => [],
  servers: () => [],
})

const emit = defineEmits<{
  (e: 'update:modelValue', value: AgentMcpOperation[]): void
}>()

const { t, te } = useI18n()
const { safePreview } = useAgentDisplay()

const serverId = ref('')
const allowedTools = ref<string[]>([])
const repinSelections = ref<Record<string, string[]>>({})
const error = ref<string | null>(null)

const approvedServers = computed(() => props.servers.filter((server) => server.approval_status === 'approved'))
const serverOptions = computed(() => [
  { value: '', label: t('components.agents.AgentMcpEditor.server_placeholder') },
  ...approvedServers.value.map((server) => ({
    value: server.id,
    label: `${server.name} (${server.transport})`,
  })),
])
const selectedServer = computed(() => props.servers.find((server) => server.id === serverId.value) ?? null)
const selectedToolNames = computed(() => toolNamesFor(selectedServer.value))
const localIds = computed(() => new Set(props.modelValue.map((op) => op.mcp_server_id)))

function toolNamesFor(server: McpServerLite | null): string[] {
  if (!server || !Array.isArray(server.tools_json)) return []
  const names = new Set<string>()
  for (const item of server.tools_json) {
    const name = item && typeof item === 'object' ? (item as Record<string, unknown>).name : undefined
    if (typeof name === 'string' && name.length > 0) names.add(name)
  }
  return [...names].sort((a, b) => a.localeCompare(b))
}

function onServerSelect(value: unknown): void {
  serverId.value = typeof value === 'string' ? value : ''
  onServerChange()
}

function onServerChange(): void {
  allowedTools.value = []
  error.value = null
}

function toggleTool(tool: string, checked: boolean | undefined): void {
  const next = new Set(allowedTools.value)
  if (checked) next.add(tool)
  else next.delete(tool)
  allowedTools.value = [...next].sort((a, b) => a.localeCompare(b))
}

function addServer(): void {
  error.value = null
  const server = selectedServer.value
  if (!server) {
    error.value = t('components.agents.AgentMcpEditor.error_select_server')
    return
  }
  if (server.approval_status !== 'approved') {
    error.value = t('components.agents.AgentMcpEditor.error_not_approved')
    return
  }
  if (localIds.value.has(server.id)) {
    error.value = t('components.agents.AgentMcpEditor.error_duplicate')
    return
  }
  emit('update:modelValue', [
    ...props.modelValue,
    {
      mcp_server_id: server.id,
      mode: 'include',
      tools_hash: server.tools_hash ?? null,
      allowed_tools: allowedTools.value.length > 0 ? [...allowedTools.value] : null,
    },
  ])
  serverId.value = ''
  allowedTools.value = []
}

function currentServerFor(entry: ResolvedMcpServerEntry): McpServerLite | null {
  if (!entry.mcpServerId) return null
  return props.servers.find((server) => server.id === entry.mcpServerId) ?? null
}

function serverToolsHash(entry: ResolvedMcpServerEntry): string | null {
  const server = currentServerFor(entry)
  if (server) return server.tools_hash ?? null
  return entry.toolsHash ?? null
}

function serverToolsChanged(entry: ResolvedMcpServerEntry): boolean {
  const server = currentServerFor(entry)
  if (!server?.tools_hash || !entry.toolsHash) return false
  return server.tools_hash !== entry.toolsHash
}

function repinToolNames(entry: ResolvedMcpServerEntry): string[] {
  return toolNamesFor(currentServerFor(entry))
}

function repinToolsFor(entry: ResolvedMcpServerEntry): string[] {
  if (!entry.mcpServerId) return []
  const selected = repinSelections.value[entry.mcpServerId]
  if (selected) return selected
  return [...(entry.allowedTools ?? [])]
}

function toggleRepinTool(entry: ResolvedMcpServerEntry, tool: string, checked: boolean | undefined): void {
  if (!entry.mcpServerId) return
  const next = new Set(repinToolsFor(entry))
  if (checked) next.add(tool)
  else next.delete(tool)
  repinSelections.value = { ...repinSelections.value, [entry.mcpServerId]: [...next].sort((a, b) => a.localeCompare(b)) }
}

function repinInherited(entry: ResolvedMcpServerEntry): void {
  error.value = null
  if (!entry.mcpServerId) return
  const selectedTools = repinToolsFor(entry)
  const existingIndex = props.modelValue.findIndex((op) => op.mcp_server_id === entry.mcpServerId)
  const next: AgentMcpOperation = {
    mcp_server_id: entry.mcpServerId,
    mode: 'repin',
    tools_hash: serverToolsHash(entry),
    allowed_tools: selectedTools.length > 0 ? [...selectedTools] : null,
  }
  if (existingIndex >= 0) {
    const rows = [...props.modelValue]
    rows[existingIndex] = next
    emit('update:modelValue', rows)
    return
  }
  emit('update:modelValue', [...props.modelValue, next])
}

function removeInherited(entry: ResolvedMcpServerEntry): void {
  error.value = null
  if (!entry.mcpServerId) return
  if (props.modelValue.some((op) => op.mcp_server_id === entry.mcpServerId)) {
    error.value = t('components.agents.AgentMcpEditor.error_duplicate')
    return
  }
  emit('update:modelValue', [
    ...props.modelValue,
    {
      mcp_server_id: entry.mcpServerId,
      mode: 'remove',
      tools_hash: null,
      allowed_tools: null,
    },
  ])
}

function removeRow(index: number): void {
  emit('update:modelValue', props.modelValue.filter((_, position) => position !== index))
}

function serverName(id: string | undefined): string {
  if (!id) return ''
  const server = props.servers.find((item) => item.id === id)
  return server?.name ?? id.slice(0, 8)
}

function serverStatus(id: string | undefined): string {
  if (!id) return ''
  const server = props.servers.find((item) => item.id === id)
  if (!server) return t('components.agents.AgentMcpEditor.status_unknown')
  const key = `components.agents.AgentMcpEditor.status_${server.approval_status}`
  return te(key) ? t(key) : server.approval_status
}

function modeLabel(mode: AgentMcpOperation['mode']): string {
  return t(`components.agents.AgentMcpEditor.mode_${mode}`)
}
</script>
