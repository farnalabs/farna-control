import { ref, watch, type Ref } from 'vue'
import { api } from '../../lib/api/client'
import { formatApiError } from '../../lib/api/formatError'
import { withTimeout } from '../../lib/requestTimeout'
import type { AgentVersionRecord } from './nodeAgentVersion'

const VERSION_PAGE_LIMIT = 100

export function useNodeAgentVersions(agentId: Ref<string | null | undefined>) {
  const versions = ref<AgentVersionRecord[]>([])
  const loading = ref(false)
  const error = ref<string | null>(null)
  let token = 0

  async function loadVersions(targetAgentId: string | null | undefined): Promise<void> {
    const requestToken = ++token
    versions.value = []
    error.value = null
    if (typeof targetAgentId !== 'string' || !targetAgentId.trim()) {
      loading.value = false
      return
    }
    loading.value = true
    try {
      const { data, error: requestError } = await withTimeout((signal) =>
        api.GET('/api/v1/agents/{agent_id}/versions', {
          params: {
            path: { agent_id: targetAgentId },
            query: { limit: VERSION_PAGE_LIMIT, status: 'published' },
          },
          signal,
        }),
      )
      if (requestToken !== token) return
      if (requestError) {
        error.value = formatApiError(requestError)
        return
      }
      versions.value = data?.items ?? []
    } catch (cause: unknown) {
      if (requestToken !== token) return
      error.value = formatApiError(cause)
    } finally {
      if (requestToken === token) loading.value = false
    }
  }

  function reload(): void {
    void loadVersions(agentId.value)
  }

  watch(
    agentId,
    (value) => {
      void loadVersions(value)
    },
    { immediate: true },
  )

  return { versions, loading, error, reload }
}
