import { computed, ref, watch } from 'vue'
import { api } from '../lib/api/client'
import { resolveDefaultWorkspaceId } from '../lib/api/workspaces'
import {
  CODE_SOURCE_PROVIDER_PROFILES,
  DEFAULT_CODE_SOURCE_PROVIDER,
  classifyHealthFailure,
  classifySourceError,
  isCodeSourceCapability,
  isCodeSourceProviderId,
  missingCapabilitiesForGoal,
  scopesForGoal,
  type CodeSourceCapability,
  type CodeSourceDescriptor,
  type CodeSourceProviderId,
  type CodeSourceTerminology,
  type OnboardingForgeSourceSelection,
  type SourceConnectedEvent,
  type SourceErrorKind,
} from './onboardingSourceSelection'
import type { FirstRunGoal } from '../stores/onboardingFirstRun'

export interface ConnectorItem {
  id: string
  name: string
  connectorTypeId: string
}

export interface UseSourceForgeConnectionOptions {
  goal: () => FirstRunGoal
  initialSelection: () => OnboardingForgeSourceSelection | null
  /** Translate the org-visible connector name for a provider. */
  connectorName: (provider: CodeSourceProviderId) => string
}

export function useSourceForgeConnection(options: UseSourceForgeConnectionOptions) {
  const initial = options.initialSelection()
  const initialProvider = initial && isCodeSourceProviderId(initial.provider)
    ? initial.provider
    : DEFAULT_CODE_SOURCE_PROVIDER

  const provider = ref<CodeSourceProviderId>(initialProvider)
  const connectors = ref<ConnectorItem[]>([])
  const connectorsLoading = ref(false)
  const connectorsError = ref(false)
  const connectorChoice = ref<string>('new')

  const token = ref('')
  const baseUrl = ref('')
  const organization = ref('')
  const connectSaving = ref(false)
  const connectError = ref<SourceErrorKind | null>(null)
  const roleRefused = ref(false)

  const connectionState = ref<'idle' | 'testing' | 'connected' | 'error'>('idle')
  const connectionError = ref<SourceErrorKind | null>(null)
  const connectedConnector = ref<SourceConnectedEvent | null>(null)
  const descriptor = ref<CodeSourceDescriptor | null>(null)
  /**
   * True once the initial connector-list load (including a pending restored
   * connector health/descriptor test) has concluded, so a restoring parent can
   * tell a failed restore from a still-pending one.
   */
  const restoreSettled = ref(false)
  const cleaningConnectorId = ref<string | null>(null)

  let requestToken = 0
  let pendingInitialConnectorId = initial?.connectorId ?? null
  const pendingCreatedConnectors = new Map<CodeSourceProviderId, string>()

  const profile = computed(() => CODE_SOURCE_PROVIDER_PROFILES[provider.value])
  const showBaseUrl = computed(() => profile.value.connection.showBaseUrl)
  const showOrganization = computed(() => profile.value.connection.showOrganization)
  const baseUrlPlaceholder = computed(() => profile.value.connection.baseUrlPlaceholder)
  const jobScopes = computed(() => scopesForGoal(options.goal()))
  const requiredTokenScopes = computed(() => profile.value.requiredTokenScopes)
  const capabilities = computed<readonly CodeSourceCapability[]>(() =>
    descriptor.value?.capabilities ?? profile.value.capabilities,
  )
  const terminology = computed<CodeSourceTerminology>(() =>
    descriptor.value?.terminology ?? profile.value.terminology,
  )
  const missingCapabilities = computed<CodeSourceCapability[]>(() =>
    missingCapabilitiesForGoal(capabilities.value, options.goal()),
  )
  const goalSupported = computed(() => missingCapabilities.value.length === 0)
  const connectionCleanupPending = computed(() => cleaningConnectorId.value !== null)

  type ConnectorTestOutcome = 'connected' | 'failed' | 'cancelled'

  const existingForProvider = computed(() =>
    connectors.value.filter(item => item.connectorTypeId === provider.value),
  )

  const canConnect = computed(() => {
    if (connectSaving.value) return false
    if (!goalSupported.value) return false
    if (!token.value.trim()) return false
    if (showOrganization.value && !organization.value.trim()) return false
    return true
  })

  function connectionNameFor(id: string): string {
    return connectors.value.find(item => item.id === id)?.name ?? id
  }

  function clearConnected(): void {
    connectedConnector.value = null
    connectionState.value = 'idle'
    connectionError.value = null
    descriptor.value = null
  }

  function resetForProviderChange(): void {
    requestToken += 1
    connectorChoice.value = 'new'
    pendingInitialConnectorId = null
    token.value = ''
    baseUrl.value = ''
    organization.value = ''
    connectError.value = null
    roleRefused.value = false
    clearConnected()
    restoreSettled.value = true
  }

  async function loadConnectors(): Promise<void> {
    connectorsLoading.value = true
    connectorsError.value = false
    let listLoaded = false
    try {
      const { data, error } = await api.GET('/api/v1/connectors', { params: { query: { page: 1, page_size: 100 } } })
      if (error || !data) {
        connectorsError.value = true
        return
      }
      const normalised: ConnectorItem[] = []
      for (const item of data.items ?? []) {
        if (!isCodeSourceProviderId(item.connector_type_id)) continue
        if (item.has_credentials !== true) continue
        if ((item.status ?? 'active') !== 'active') continue
        if ((item.visibility ?? 'org') !== 'org') continue
        normalised.push({ id: item.id, name: item.name, connectorTypeId: item.connector_type_id })
      }
      connectors.value = normalised
      if (pendingInitialConnectorId) {
        const pendingId = pendingInitialConnectorId
        pendingInitialConnectorId = null
        const match = normalised.find(item => item.id === pendingId)
        if (match) {
          connectorChoice.value = `existing:${match.id}`
          await testConnector(match.id)
        }
      }
      listLoaded = true
    } catch {
      connectorsError.value = true
    } finally {
      connectorsLoading.value = false
      if (listLoaded) restoreSettled.value = true
    }
  }

  function chooseConnector(value: string | number): void {
    const next = String(value)
    if (cleaningConnectorId.value !== null && next === `existing:${cleaningConnectorId.value}`) return
    connectorChoice.value = next
    connectError.value = null
    roleRefused.value = false
    clearConnected()
    if (next === 'new') {
      requestToken += 1
      return
    }
    const id = next.replace(/^existing:/, '')
    void testConnector(id)
  }

  function chooseNewConnection(): void {
    if (cleaningConnectorId.value !== null) return
    connectorChoice.value = 'new'
    connectionError.value = null
    connectionState.value = 'idle'
    connectedConnector.value = null
    descriptor.value = null
    connectError.value = null
  }

  function retryConnection(): void {
    if (cleaningConnectorId.value !== null) return
    void testConnector(connectorChoice.value.replace(/^existing:/, ''))
  }

  function retryNewConnection(): void {
    void connectNew()
  }

  async function loadDescriptor(connectorId: string, name: string, requestId: number): Promise<ConnectorTestOutcome> {
    try {
      const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/code-source', {
        params: { path: { connector_id: connectorId } },
      })
      if (requestId !== requestToken) return 'cancelled'
      if (error || !data) {
        connectionState.value = 'error'
        connectionError.value = classifySourceError(error, response?.status, 'list')
        return 'failed'
      }
      if (!isCodeSourceProviderId(data.provider)) {
        connectionState.value = 'error'
        connectionError.value = 'unsupported'
        return 'failed'
      }
      const fallbackProfile = CODE_SOURCE_PROVIDER_PROFILES[data.provider]
      const declaredCapabilities = (data.capabilities ?? []).filter(isCodeSourceCapability)
      const declaredTerminology: CodeSourceTerminology = {
        repository: data.terminology?.repository ?? fallbackProfile.terminology.repository,
        pull_request: data.terminology?.pull_request ?? fallbackProfile.terminology.pull_request,
        review: data.terminology?.review ?? fallbackProfile.terminology.review,
      }
      descriptor.value = {
        provider: data.provider,
        capabilities: declaredCapabilities,
        terminology: declaredTerminology,
      }
      connectionState.value = 'connected'
      connectionError.value = null
      connectedConnector.value = {
        connectorId,
        provider: data.provider,
        connectorName: name,
        capabilities: declaredCapabilities,
        terminology: declaredTerminology,
      }
      clearPendingCreatedById(connectorId)
      return 'connected'
    } catch (err: unknown) {
      if (requestId !== requestToken) return 'cancelled'
      connectionState.value = 'error'
      connectionError.value = classifySourceError(err, undefined, 'list')
      return 'failed'
    }
  }

  function clearPendingCreatedById(connectorId: string): void {
    for (const [pendingProvider, pendingId] of pendingCreatedConnectors) {
      if (pendingId === connectorId) pendingCreatedConnectors.delete(pendingProvider)
    }
  }

  async function testConnector(connectorId: string): Promise<ConnectorTestOutcome> {
    if (cleaningConnectorId.value === connectorId) return 'cancelled'
    const requestId = ++requestToken
    connectionState.value = 'testing'
    connectionError.value = null
    connectedConnector.value = null
    descriptor.value = null
    try {
      const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/health', {
        params: { path: { connector_id: connectorId } },
      })
      if (requestId !== requestToken) return 'cancelled'
      if (error || !data) {
        connectionState.value = 'error'
        connectionError.value = classifySourceError(error, response?.status, 'health')
        return 'failed'
      }
      const failure = classifyHealthFailure(data.ok, data.detail)
      if (failure) {
        connectionState.value = 'error'
        connectionError.value = failure
        return 'failed'
      }
      return await loadDescriptor(connectorId, connectionNameFor(connectorId), requestId)
    } catch (err: unknown) {
      if (requestId !== requestToken) return 'cancelled'
      connectionState.value = 'error'
      connectionError.value = classifySourceError(err, undefined, 'health')
      return 'failed'
    }
  }

  function upsertConnector(item: ConnectorItem): void {
    connectors.value = [...connectors.value.filter(existing => existing.id !== item.id), item]
  }

  function enterAskAdmin(): void {
    token.value = ''
    connectError.value = null
    roleRefused.value = true
    clearConnected()
  }

  interface ConnectOutcome {
    data?: { id: string; name: string; connector_type_id: string } | undefined
    error?: unknown
    response?: { status?: number } | undefined
  }

  async function submitNewConnector(
    providerId: CodeSourceProviderId,
    credential: string,
    config: Record<string, unknown>,
    updatingId: string | null,
  ): Promise<ConnectOutcome> {
    if (updatingId) {
      return api.PATCH('/api/v1/connectors/{connector_id}', {
        params: { path: { connector_id: updatingId } },
        body: { credentials: credential, config_json: config },
      })
    }
    return api.POST('/api/v1/connectors', {
      body: {
        workspace_id: await resolveDefaultWorkspaceId(),
        name: options.connectorName(providerId),
        connector_type_id: providerId,
        credentials: credential,
        config_json: config,
        allowed_operations: [],
        visibility: 'org',
        tier: 'native',
      },
    })
  }

  function handleConnectFailure(kind: SourceErrorKind, updatingId: string | null): void {
    if (kind === 'role_refused') {
      enterAskAdmin()
      return
    }
    if (updatingId && kind === 'not_found') {
      clearPendingCreatedById(updatingId)
    }
    connectError.value = kind
  }

  function keepUnverifiedConnectionFailureVisible(
    connectorId: string,
    providerId: CodeSourceProviderId,
    flowToken: number,
  ): void {
    if (requestToken !== flowToken || provider.value !== providerId) return
    connectionError.value ??= 'provider_error'
    connectionState.value = 'error'
    connectedConnector.value = null
    connectorChoice.value = `existing:${connectorId}`
  }

  async function discardUnverifiedConnector(
    connectorId: string,
    providerId: CodeSourceProviderId,
    flowToken: number,
  ): Promise<boolean> {
    cleaningConnectorId.value = connectorId
    try {
      const { error, response } = await api.DELETE('/api/v1/connectors/{connector_id}', {
        params: { path: { connector_id: connectorId } },
      })
      if (error || (typeof response?.status === 'number' && response.status >= 400)) {
        console.warn('[onboarding-source] failed to delete unverified connector', connectorId, response?.status)
        keepUnverifiedConnectionFailureVisible(connectorId, providerId, flowToken)
        return false
      }
      connectors.value = connectors.value.filter(item => item.id !== connectorId)
      clearPendingCreatedById(connectorId)
      if (requestToken === flowToken && provider.value === providerId) {
        connectError.value = connectionError.value ?? 'provider_error'
        clearConnected()
        connectorChoice.value = 'new'
      }
      return true
    } catch (err: unknown) {
      console.warn('[onboarding-source] failed to delete unverified connector', connectorId, err)
      keepUnverifiedConnectionFailureVisible(connectorId, providerId, flowToken)
      return false
    } finally {
      cleaningConnectorId.value = null
    }
  }

  async function discardSupersededCreatedConnector(
    connectorId: string,
    providerId: CodeSourceProviderId,
    connector: ConnectorItem,
  ): Promise<void> {
    try {
      const { error, response } = await api.DELETE('/api/v1/connectors/{connector_id}', {
        params: { path: { connector_id: connectorId } },
      })
      if (error || (typeof response?.status === 'number' && response.status >= 400)) {
        console.warn('[onboarding-source] failed to delete superseded connector', connectorId, response?.status)
        pendingCreatedConnectors.set(providerId, connectorId)
        upsertConnector(connector)
        return
      }
      connectors.value = connectors.value.filter(item => item.id !== connectorId)
      clearPendingCreatedById(connectorId)
    } catch (err: unknown) {
      console.warn('[onboarding-source] failed to delete superseded connector', connectorId, err)
      pendingCreatedConnectors.set(providerId, connectorId)
      upsertConnector(connector)
    }
  }

  function buildConnectConfig(): Record<string, unknown> {
    const config: Record<string, unknown> = {}
    if (showBaseUrl.value && baseUrl.value.trim()) config.base_url = baseUrl.value.trim()
    if (showOrganization.value) config.organization = organization.value.trim()
    return config
  }

  async function discardStaleConnectResult(
    data: ConnectOutcome['data'],
    error: unknown,
    updatingId: string | null,
    providerId: CodeSourceProviderId,
  ): Promise<void> {
    if (!error && data?.id && !updatingId) {
      await discardSupersededCreatedConnector(data.id, providerId, {
        id: data.id,
        name: data.name,
        connectorTypeId: data.connector_type_id,
      })
    }
  }

  async function connectNew(): Promise<void> {
    if (!canConnect.value) return
    const requestId = ++requestToken
    const providerId = provider.value
    const credential = token.value.trim()
    connectSaving.value = true
    connectError.value = null
    roleRefused.value = false
    connectionState.value = 'idle'
    connectionError.value = null
    connectedConnector.value = null
    descriptor.value = null
    const config = buildConnectConfig()
    const updatingId = pendingCreatedConnectors.get(providerId) ?? null
    try {
      const { data, error, response } = await submitNewConnector(providerId, credential, config, updatingId)
      if (requestId !== requestToken) {
        await discardStaleConnectResult(data, error, updatingId, providerId)
        return
      }
      if (error || !data) {
        handleConnectFailure(classifySourceError(error, response?.status, 'connect'), updatingId)
        return
      }
      if (!updatingId) pendingCreatedConnectors.set(providerId, data.id)
      upsertConnector({ id: data.id, name: data.name, connectorTypeId: data.connector_type_id })
      connectorChoice.value = `existing:${data.id}`
      const outcome = await testConnector(data.id)
      if (outcome === 'connected') {
        token.value = ''
      } else if (outcome === 'failed' && !updatingId) {
        await discardUnverifiedConnector(data.id, providerId, requestToken)
      }
    } catch (err: unknown) {
      if (requestId !== requestToken) return
      if (err instanceof Error && err.name === 'DefaultWorkspaceResolutionError') {
        handleConnectFailure('workspace_resolution', updatingId)
        return
      }
      handleConnectFailure(classifySourceError(err, undefined, 'connect'), updatingId)
    } finally {
      connectSaving.value = false
    }
  }

  watch(provider, () => {
    resetForProviderChange()
  })

  function dispose(): void {
    requestToken += 1
    token.value = ''
  }

  return {
    provider,
    connectors,
    connectorsLoading,
    connectorsError,
    connectorChoice,
    token,
    baseUrl,
    organization,
    connectSaving,
    connectError,
    roleRefused,
    connectionState,
    connectionError,
    connectedConnector,
    descriptor,
    restoreSettled,
    connectionCleanupPending,
    profile,
    showBaseUrl,
    showOrganization,
    baseUrlPlaceholder,
    jobScopes,
    requiredTokenScopes,
    capabilities,
    terminology,
    missingCapabilities,
    goalSupported,
    existingForProvider,
    canConnect,
    connectionNameFor,
    clearConnected,
    loadConnectors,
    chooseConnector,
    chooseNewConnection,
    retryConnection,
    retryNewConnection,
    testConnector,
    enterAskAdmin,
    connectNew,
    dispose,
  }
}
