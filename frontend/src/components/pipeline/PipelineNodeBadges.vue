<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { ConnectorBadgeSource } from './nodes/NodeRegistry'

/**
 * Semantic node badges for the pipeline canvas (FAR-2462).
 *
 * Every badge is DERIVED from a field that already exists on the pipeline
 * graph contract (`PipelineGraphNode` in lib/api/schema.ts) — never a
 * hand-authored label and never an inferred claim:
 *
 *  - connector  : `connector_binding.instance_id` is set (a real binding)
 *  - dispatch   : `connector_binding.resource` / `.dispatch_action`
 *  - operation  : `connector_binding.operation` (query | write | dispatch)
 *  - router     : `router_config.rules.length` (router node only)
 *  - hitl       : `hitl_config` present on a hitl node
 *  - check       : `hitl_config.check_condition` (an check-referenced gate)
 *
 * A node with none of these renders nothing at all, so the canvas stays
 * quiet and the extra density only appears where a real binding exists.
 * The human-readable detail is additive and hidden in the tooltip when the
 * card is too narrow; the badge kind alone is still readable.
 */
type BadgeKind = 'connector' | 'dispatch' | 'operation' | 'router' | 'hitl' | 'check'

type SemanticBadge = {
  kind: BadgeKind
  label: string
  detail?: string
  testId: string
}

const props = defineProps<{
  node: Record<string, unknown>
  connectors?: ConnectorBadgeSource[]
}>()

const { t } = useI18n()

function nonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function connectorBadges(
  binding: Record<string, unknown> | null,
  connectors: ConnectorBadgeSource[] | undefined,
): SemanticBadge[] {
  if (!binding) {
    return []
  }
  const boundInstanceId = binding.instance_id
  if (!nonEmptyString(boundInstanceId)) {
    return []
  }

  const bindingType = binding.type
  const result: SemanticBadge[] = [
    {
      kind: 'connector',
      label: t('views.PipelineEditorView.semantic_badge_connector'),
      detail: nonEmptyString(bindingType) ? bindingType : undefined,
      testId: 'pipeline-node-semantic-connector',
    },
  ]

  const connector = connectors?.find((item) => item.id === boundInstanceId)
  const declaredOperations = connector?.allowed_operations
  const allowedOperations = Array.isArray(declaredOperations)
    ? declaredOperations.filter(nonEmptyString)
    : []

  if (allowedOperations.length > 0) {
    result.push({
      kind: 'operation',
      label: t('views.PipelineEditorView.semantic_badge_allowed_operations'),
      detail: allowedOperations.join(', '),
      testId: 'pipeline-node-semantic-allowed-operations',
    })
  }

  const operation = binding.operation
  if (nonEmptyString(operation) && operation !== 'dispatch') {
    result.push({
      kind: 'operation',
      label: t('views.PipelineEditorView.semantic_badge_operation'),
      detail: operation,
      testId: 'pipeline-node-semantic-operation',
    })
  }

  return result
}

function dispatchBadges(
  nodeType: unknown,
  binding: Record<string, unknown> | null,
): SemanticBadge[] {
  if (nodeType !== 'dispatch' || !binding) {
    return []
  }

  const parts = [binding.resource, binding.dispatch_action]
    .filter(nonEmptyString)
    .join(' · ')
  if (parts.length === 0) {
    return []
  }

  return [
    {
      kind: 'dispatch',
      label: t('views.PipelineEditorView.semantic_badge_dispatch'),
      detail: parts,
      testId: 'pipeline-node-semantic-dispatch',
    },
  ]
}

function routerBadges(
  nodeType: unknown,
  routerConfig: unknown,
): SemanticBadge[] {
  if (nodeType !== 'router' || !isPlainObject(routerConfig)) {
    return []
  }

  const rules = routerConfig.rules
  if (!Array.isArray(rules) || rules.length === 0) {
    return []
  }

  return [
    {
      kind: 'router',
      label: t('views.PipelineEditorView.semantic_badge_router'),
      detail: t('views.PipelineEditorView.semantic_badge_rule_count', { count: rules.length }, rules.length),
      testId: 'pipeline-node-semantic-router',
    },
  ]
}

function hitlBadges(
  nodeType: unknown,
  hitlConfigInput: unknown,
): SemanticBadge[] {
  if (nodeType !== 'hitl' || !isPlainObject(hitlConfigInput)) {
    return []
  }

  const hitlConfig = hitlConfigInput
  const gateLabel = hitlConfig.label
  const result: SemanticBadge[] = [
    {
      kind: 'hitl',
      label: t('views.PipelineEditorView.semantic_badge_hitl'),
      detail: nonEmptyString(gateLabel) ? gateLabel : undefined,
      testId: 'pipeline-node-semantic-hitl',
    },
  ]

  const declaredCheckCondition = hitlConfig.check_condition
  const checkCondition = isPlainObject(declaredCheckCondition) ? declaredCheckCondition : null
  const checkName = checkCondition?.check_name
  if (checkCondition && nonEmptyString(checkName)) {
    result.push({
      kind: 'check',
      label: t('views.PipelineEditorView.semantic_badge_check'),
      detail: checkName,
      testId: 'pipeline-node-semantic-check',
    })
  }

  return result
}

const badges = computed<SemanticBadge[]>(() => {
  const node = props.node
  const nodeType = node?.node_type
  const declaredBinding = node?.connector_binding
  const binding = isPlainObject(declaredBinding) ? declaredBinding : null

  return [
    ...connectorBadges(binding, props.connectors),
    ...dispatchBadges(nodeType, binding),
    ...routerBadges(nodeType, node?.router_config),
    ...hitlBadges(nodeType, node?.hitl_config),
  ]
})
</script>

<template>
  <div
    v-if="badges.length > 0"
    class="mt-1 flex max-w-56 flex-wrap gap-1"
    data-testid="pipeline-node-semantic-badges"
  >
    <span
      v-for="badge in badges"
      :key="badge.testId"
      class="inline-flex max-w-full items-center gap-1 rounded bg-background/70 px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground ring-1 ring-inset ring-border/70"
      :data-testid="badge.testId"
      :title="badge.detail ? `${badge.label}: ${badge.detail}` : badge.label"
    >
      <span class="truncate">{{ badge.label }}</span>
      <span v-if="badge.detail" class="max-w-32 truncate font-normal">{{ badge.detail }}</span>
    </span>
  </div>
</template>
