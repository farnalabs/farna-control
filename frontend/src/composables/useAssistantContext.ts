import { defineStore } from 'pinia'
import { readonly, ref, toRef, watch } from 'vue'
import { useRoute } from 'vue-router'
import type { PageContext } from '@/types/assistant'
import { useAssistantStore } from './useAssistantStore'

const RUN_ROUTE_NAMES = new Set(['run-detail', 'run-agent-activity'])

export function extractEntities(routeName: string | null | undefined, params: Record<string, string>): string[] {
  const entities: string[] = []
  const id = params.id?.trim()
  if (!id) return entities
  if (routeName === 'pipeline-editor') {
    entities.push(`pipeline:${id}`)
  } else if (routeName && RUN_ROUTE_NAMES.has(routeName)) {
    entities.push(`run:${id}`)
  }
  return entities
}

function emptyPageContext(): PageContext {
  return {
    schema_version: 1,
    route: '',
    params: {},
    entities: [],
    visible: [],
    typed: [],
    dirty: [],
    truncated: false,
  }
}

function clonePageContext(context: PageContext): PageContext {
  return {
    ...context,
    params: { ...context.params },
    entities: [...context.entities],
    visible: [...context.visible],
    typed: [...context.typed],
    dirty: [...context.dirty],
  }
}

function resolveRouteParams(params: Record<string, unknown>): Record<string, string> {
  const resolved: Record<string, string> = {}
  for (const [key, value] of Object.entries(params)) {
    if (typeof value === 'string') {
      resolved[key] = value
    } else if (Array.isArray(value)) {
      resolved[key] = typeof value[0] === 'string' ? value[0] : ''
    } else {
      resolved[key] = ''
    }
  }
  return resolved
}

export const useAssistantContextStore = defineStore('assistant-context', () => {
  const route = useRoute()
  const pageContext = ref<PageContext>(emptyPageContext())
  const assistantStore = useAssistantStore()

  watch(
    () => [route.name, route.params, route.path] as const,
    ([name, params]) => {
      const resolved = resolveRouteParams(params as Record<string, unknown>)
      const routeName = typeof name === 'string' ? name : null
      const next: PageContext = {
        schema_version: 1,
        route: routeName ?? route.path,
        params: resolved,
        entities: extractEntities(routeName, resolved),
        visible: [],
        typed: [],
        dirty: [],
        truncated: false,
      }
      pageContext.value = next
      assistantStore.setPageContext(clonePageContext(next))
    },
    { immediate: true, deep: true },
  )

  return { pageContext }
})

export function useAssistantContext() {
  const store = useAssistantContextStore()
  return { pageContext: readonly(toRef(store, 'pageContext')) }
}
