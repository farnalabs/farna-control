<template>
  <div class="page-wide">
    <PageHeader
      :title="$t('views.AdminUpdateCheckView.title')"
      :subtitle="$t('views.AdminUpdateCheckView.subtitle')"
    />

    <!-- Persistent live regions (WCAG 4.1.3). They are mounted from the first
         render and stay empty until an action resolves, so the result of an
         action is an UPDATE to an existing region, not an insertion that
         assistive tech silently misses. Success is polite; failure is
         assertive. -->
    <p class="sr-only" aria-live="polite" data-testid="update-check-status-live">
      {{ statusAnnouncement }}
    </p>
    <p class="sr-only" aria-live="assertive" data-testid="update-check-error-live">
      {{ errorAnnouncement }}
    </p>

    <div
      v-if="loading"
      class="flex items-center justify-center gap-3 py-8 text-sm text-muted-foreground"
      aria-live="polite"
      data-testid="update-check-loading"
    >
      <LoadingSpinner :padded="false" size="sm" />
      <span>{{ $t('views.AdminUpdateCheckView.loading') }}</span>
    </div>

    <!-- A 403 on the status read renders the established permission state, not
         a toast. Authorization stays enforced by the backend either way. -->
    <div v-else-if="loadPermissionDenied" data-testid="update-check-permission-denied">
      <Notice variant="warning" :icon="false" class="text-sm">
        <p class="font-semibold">{{ $t('views.AdminUpdateCheckView.permission_denied_title') }}</p>
        <p class="mt-1">{{ $t('views.AdminUpdateCheckView.permission_denied_description') }}</p>
      </Notice>
    </div>

    <div v-else-if="loadError" data-testid="update-check-load-error-region">
      <ErrorAlert
        data-testid="update-check-load-error"
        :message="$t('views.AdminUpdateCheckView.load_error', { error: loadError })"
        :on-retry="load"
        retry-test-id="update-check-retry"
      />
    </div>

    <template v-else-if="status">
      <DataCard
        variant="bordered"
        heading-level="h2"
        :title="$t('views.AdminUpdateCheckView.status_title')"
      >
        <!-- The state headline is the server's own message, rendered verbatim so
             an egress-blocked (disabled) or unknown check reads exactly as the
             server intends (naming FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED when
             egress is blocked) and never as "up to date". -->
        <div class="flex flex-wrap items-center gap-2">
          <Badge :variant="stateVariant" data-testid="update-check-state">{{ stateLabel }}</Badge>
          <p class="text-sm font-medium" data-testid="update-check-message">{{ status.message }}</p>
        </div>

        <dl class="mt-4 grid gap-3 sm:grid-cols-2">
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.running_version') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-running-version">
              {{ status.running_version }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.egress_label') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-egress-allowed">
              {{ status.egress_allowed ? $t('views.AdminUpdateCheckView.egress_allowed') : $t('views.AdminUpdateCheckView.egress_blocked') }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.enabled_label') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-enabled">
              {{ status.auto_check_enabled ? $t('views.AdminUpdateCheckView.enabled') : $t('views.AdminUpdateCheckView.disabled') }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.latest_version') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-latest-version">
              {{ status.latest_version ?? $t('views.AdminUpdateCheckView.latest_unknown') }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.feed_url') }}</dt>
            <dd class="mt-0.5 break-all text-sm font-medium" data-testid="update-check-feed-url">
              {{ status.feed_url || $t('views.AdminUpdateCheckView.feed_url_none') }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.interval') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-interval">
              {{ status.interval_seconds }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.last_check_at') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-last-check-at">
              {{ status.last_check_at ?? $t('views.AdminUpdateCheckView.never') }}
            </dd>
          </div>
          <div>
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.last_check_result') }}</dt>
            <dd class="mt-0.5 text-sm font-medium" data-testid="update-check-last-check-result">
              {{ resultLabel }}
            </dd>
          </div>
          <div v-if="status.last_check_error">
            <dt class="text-xs font-medium text-muted-foreground">{{ $t('views.AdminUpdateCheckView.last_check_error') }}</dt>
            <dd class="mt-0.5 break-words text-sm font-medium" data-testid="update-check-last-check-error">
              {{ status.last_check_error }}
            </dd>
          </div>
        </dl>
      </DataCard>

      <section class="mt-6" :aria-label="$t('views.AdminUpdateCheckView.advisories_title')">
        <h2 class="mb-2 text-sm font-semibold">{{ $t('views.AdminUpdateCheckView.advisories_title') }}</h2>

        <div v-if="sortedAdvisories.length === 0" data-testid="update-check-advisories-empty">
          <EmptyState
            variant="bare"
            :title="$t('views.AdminUpdateCheckView.advisories_empty_title')"
            :description="$t('views.AdminUpdateCheckView.advisories_empty_description')"
          />
        </div>

        <div v-else class="table-wrapper" data-testid="update-check-advisories">
          <table class="w-full text-left text-sm">
            <caption class="sr-only">{{ $t('views.AdminUpdateCheckView.advisories_caption') }}</caption>
            <thead>
              <tr>
                <th scope="col" class="table-header">{{ $t('views.AdminUpdateCheckView.column_identifier') }}</th>
                <th scope="col" class="table-header">{{ $t('views.AdminUpdateCheckView.column_severity') }}</th>
                <th scope="col" class="table-header">{{ $t('views.AdminUpdateCheckView.column_fixed_in') }}</th>
                <th scope="col" class="table-header">{{ $t('views.AdminUpdateCheckView.column_status') }}</th>
                <th scope="col" class="table-header">{{ $t('views.AdminUpdateCheckView.column_summary') }}</th>
                <th scope="col" class="table-header">{{ $t('views.AdminUpdateCheckView.column_link') }}</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border">
              <tr v-for="advisory in sortedAdvisories" :key="advisory.identifier" class="align-top" data-testid="update-check-advisory-row">
                <th scope="row" class="table-cell font-mono text-xs" data-testid="update-check-advisory-identifier">
                  {{ advisory.identifier }}
                </th>
                <td class="table-cell" data-testid="update-check-advisory-severity">
                  {{ severityLabel(advisory.severity) }}
                </td>
                <td class="table-cell font-mono text-xs" data-testid="update-check-advisory-fixed-in">
                  {{ advisory.fixed_in }}
                </td>
                <td class="table-cell" data-testid="update-check-advisory-status">
                  <Badge :variant="advisory.affected ? 'danger' : 'success'">
                    {{ advisory.affected ? $t('views.AdminUpdateCheckView.advisory_affected') : $t('views.AdminUpdateCheckView.advisory_not_affected') }}
                  </Badge>
                </td>
                <td class="table-cell" data-testid="update-check-advisory-summary">{{ advisory.summary }}</td>
                <td class="table-cell" data-testid="update-check-advisory-link">
                  <a
                    v-if="advisory.href"
                    :href="advisory.href"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="text-primary-text hover:underline"
                  >
                    {{ $t('views.AdminUpdateCheckView.advisory_link') }}
                  </a>
                  <span v-else class="text-muted-foreground">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <DataCard
        class="mt-6"
        variant="bordered"
        heading-level="h2"
        :title="$t('views.AdminUpdateCheckView.controls_title')"
        :description="$t('views.AdminUpdateCheckView.controls_description')"
        data-testid="update-check-controls"
      >
        <!-- A 403 from any control renders the permission state in place of the
             controls rather than an error toast. -->
        <div v-if="actionPermissionDenied" data-testid="update-check-action-permission-denied">
          <Notice variant="warning" :icon="false" class="text-sm">
            <p class="font-semibold">{{ $t('views.AdminUpdateCheckView.action_permission_denied_title') }}</p>
            <p class="mt-1">{{ $t('views.AdminUpdateCheckView.action_permission_denied_description') }}</p>
          </Notice>
        </div>

        <template v-else>
          <form class="space-y-4" @submit.prevent="saveConfig">
            <div>
              <Checkbox
                v-model="form.autoCheckEnabled"
                :label="$t('views.AdminUpdateCheckView.enable_label')"
                wrapper-class="flex items-center gap-2 text-sm cursor-pointer"
                control-class="h-4 w-4 rounded border-input"
                data-testid="update-check-enabled-toggle"
              />
            </div>
            <Field id="update-check-feed-url" :label="$t('views.AdminUpdateCheckView.feed_url_input_label')">
              <Input
                v-model="form.feedUrl"
                type="url"
                :placeholder="$t('views.AdminUpdateCheckView.feed_url_placeholder')"
                class="w-full px-3 py-2 text-sm border rounded-md bg-background focus:outline-none focus:ring-2 focus:ring-primary/20"
                data-testid="update-check-feed-url-input"
              />
            </Field>
            <Field id="update-check-interval" :label="$t('views.AdminUpdateCheckView.interval_input_label')">
              <Input
                v-model="form.intervalSeconds"
                type="number"
                min="3600"
                class="w-full px-3 py-2 text-sm border rounded-md bg-background focus:outline-none focus:ring-2 focus:ring-primary/20 sm:w-48"
                data-testid="update-check-interval-input"
              />
            </Field>
            <div class="flex flex-wrap gap-3">
              <Button type="submit" :disabled="busy" data-testid="update-check-save">
                {{ $t('views.AdminUpdateCheckView.save') }}
              </Button>
              <Button
                v-if="isSystemAdmin"
                type="button"
                variant="secondary"
                :disabled="busy || !status.egress_allowed"
                :aria-describedby="!status.egress_allowed ? 'update-check-egress-blocked' : undefined"
                data-testid="update-check-run"
                @click="runCheck"
              >
                {{ $t('views.AdminUpdateCheckView.run_now') }}
              </Button>
            </div>
            <p
              v-if="!status.egress_allowed"
              id="update-check-egress-blocked"
              class="text-sm text-muted-foreground"
              data-testid="update-check-egress-blocked"
            >
              {{ $t('views.AdminUpdateCheckView.egress_blocked_hint') }}
            </p>
          </form>

          <form class="mt-6 space-y-4 border-t border-border pt-4" @submit.prevent="importManifest">
            <div>
              <h3 class="text-sm font-semibold">{{ $t('views.AdminUpdateCheckView.import_title') }}</h3>
              <p class="mt-1 text-sm text-muted-foreground">{{ $t('views.AdminUpdateCheckView.import_description') }}</p>
            </div>
            <div>
              <label for="update-check-import-manifest" class="block text-xs font-medium text-muted-foreground">
                {{ $t('views.AdminUpdateCheckView.import_manifest_label') }}
              </label>
              <FileInput
                id="update-check-import-manifest"
                class="mt-1"
                data-testid="update-check-import-manifest-input"
                @change="onManifestChange"
              />
            </div>
            <div>
              <label for="update-check-import-signature" class="block text-xs font-medium text-muted-foreground">
                {{ $t('views.AdminUpdateCheckView.import_signature_label') }}
              </label>
              <FileInput
                id="update-check-import-signature"
                class="mt-1"
                data-testid="update-check-import-signature-input"
                @change="onSignatureChange"
              />
            </div>
            <div>
              <label for="update-check-import-artifacts" class="block text-xs font-medium text-muted-foreground">
                {{ $t('views.AdminUpdateCheckView.import_artifacts_label') }}
              </label>
              <FileInput
                id="update-check-import-artifacts"
                class="mt-1"
                multiple
                data-testid="update-check-import-artifacts-input"
                @change="onArtifactsChange"
              />
            </div>
            <Button type="submit" :disabled="busy" data-testid="update-check-import">
              {{ $t('views.AdminUpdateCheckView.import') }}
            </Button>
          </form>
        </template>
      </DataCard>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import PageHeader from '../components/shared/PageHeader.vue'
import DataCard from '../components/ui/DataCard.vue'
import Badge from '../components/ui/Badge.vue'
import Button from '../components/ui/Button.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import FileInput from '../components/ui/FileInput.vue'
import Notice from '../components/shared/Notice.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import EmptyState from '../components/shared/EmptyState.vue'
import LoadingSpinner from '../components/shared/LoadingSpinner.vue'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { safeExternalUrl } from '../lib/safeUrl'
import { useCurrentUser } from '../composables/useCurrentUser'
import type { components } from '../lib/api/schema'

type UpdateCheckStatus = components['schemas']['UpdateCheckStatusPayload']
type Advisory = components['schemas']['AdvisoryPayload']
type RenderableAdvisory = Advisory & { href: string | null }
type ImportBody = components['schemas']['Body_import_update_check_manifest_api_v1_admin_update_check_import_post']

const { t } = useI18n()
const { isSystemAdmin } = useCurrentUser()

const status = ref<UpdateCheckStatus | null>(null)
const loading = ref(true)
const loadError = ref<string | null>(null)
const loadPermissionDenied = ref(false)
const actionPermissionDenied = ref(false)
const busy = ref(false)

const statusAnnouncement = ref('')
const errorAnnouncement = ref('')

const form = reactive({
  autoCheckEnabled: false,
  feedUrl: '',
  intervalSeconds: 86400,
})

const manifestFile = ref<File | null>(null)
const signatureFile = ref<File | null>(null)
const artifactFiles = ref<File[]>([])

/** A 403 (or the backend's system-admin refusal detail) is a permission state,
 *  never a generic error. Mirrors the sibling system-admin admin surfaces. */
function isForbidden(error: unknown, response?: { status?: number }): boolean {
  if (response?.status === 403) return true
  if (!error || typeof error !== 'object') return false
  const candidate = error as { status?: unknown; detail?: unknown }
  return candidate.status === 403
    || (typeof candidate.detail === 'string' && /requires system admin role/i.test(candidate.detail))
}

function syncFormFromStatus(next: UpdateCheckStatus): void {
  form.autoCheckEnabled = next.auto_check_enabled
  form.feedUrl = next.feed_url
  form.intervalSeconds = next.interval_seconds
}

function announceStatus(message: string): void {
  // Clear first so a repeated identical message is still an announced change.
  statusAnnouncement.value = ''
  errorAnnouncement.value = ''
  void nextTick(() => { statusAnnouncement.value = message })
}

function announceError(message: string): void {
  statusAnnouncement.value = ''
  errorAnnouncement.value = ''
  void nextTick(() => { errorAnnouncement.value = message })
}

async function load(): Promise<void> {
  loading.value = true
  loadError.value = null
  loadPermissionDenied.value = false
  try {
    const res = await api.GET('/api/v1/admin/update-check')
    if (res.error) {
      if (isForbidden(res.error, res.response)) {
        loadPermissionDenied.value = true
      } else {
        loadError.value = formatApiError(res.error)
      }
      return
    }
    if (res.data) {
      status.value = res.data
      syncFormFromStatus(res.data)
    }
  } catch (err) {
    loadError.value = formatApiError(err)
  } finally {
    loading.value = false
  }
}

function applyStatus(next: UpdateCheckStatus): void {
  status.value = next
  syncFormFromStatus(next)
}

async function saveConfig(): Promise<void> {
  if (busy.value) return
  busy.value = true
  try {
    const res = await api.PUT('/api/v1/admin/update-check/config', {
      body: {
        auto_check_enabled: form.autoCheckEnabled,
        feed_url: form.feedUrl.trim(),
        interval_seconds: Number(form.intervalSeconds),
      },
    })
    if (res.error) {
      if (isForbidden(res.error, res.response)) {
        actionPermissionDenied.value = true
        announceError(t('views.AdminUpdateCheckView.action_permission_denied_title'))
      } else {
        announceError(t('views.AdminUpdateCheckView.announce_action_failed', { error: formatApiError(res.error) }))
      }
      return
    }
    if (res.data) {
      applyStatus(res.data)
      announceStatus(t('views.AdminUpdateCheckView.announce_saved'))
    }
  } catch (err) {
    announceError(t('views.AdminUpdateCheckView.announce_action_failed', { error: formatApiError(err) }))
  } finally {
    busy.value = false
  }
}

async function runCheck(): Promise<void> {
  if (busy.value) return
  if (!status.value?.egress_allowed) return
  busy.value = true
  try {
    const res = await api.POST('/api/v1/admin/update-check/run')
    if (res.error) {
      if (isForbidden(res.error, res.response)) {
        actionPermissionDenied.value = true
        announceError(t('views.AdminUpdateCheckView.action_permission_denied_title'))
      } else {
        announceError(t('views.AdminUpdateCheckView.announce_action_failed', { error: formatApiError(res.error) }))
      }
      return
    }
    if (res.data) {
      applyStatus(res.data)
      // A tampered/unreachable feed is recorded as a FAILED check on a 200
      // response; surface the server's error in the assertive region.
      if (res.data.last_check_result === 'failed') {
        announceError(
          t('views.AdminUpdateCheckView.announce_check_failed', {
            error: res.data.last_check_error ?? res.data.message,
          }),
        )
      } else {
        announceStatus(t('views.AdminUpdateCheckView.announce_checked', { message: res.data.message }))
      }
    }
  } catch (err) {
    announceError(t('views.AdminUpdateCheckView.announce_action_failed', { error: formatApiError(err) }))
  } finally {
    busy.value = false
  }
}

function onManifestChange(event: Event): void {
  manifestFile.value = (event.target as HTMLInputElement).files?.[0] ?? null
}

function onSignatureChange(event: Event): void {
  signatureFile.value = (event.target as HTMLInputElement).files?.[0] ?? null
}

function onArtifactsChange(event: Event): void {
  artifactFiles.value = Array.from((event.target as HTMLInputElement).files ?? [])
}

async function importManifest(): Promise<void> {
  if (busy.value) return
  if (!manifestFile.value || !signatureFile.value) {
    announceError(t('views.AdminUpdateCheckView.import_requires_files'))
    return
  }
  busy.value = true
  try {
    const body = new FormData()
    body.append('manifest', manifestFile.value)
    body.append('signature', signatureFile.value)
    for (const artifact of artifactFiles.value) {
      body.append('artifacts', artifact)
    }
    const res = await api.POST('/api/v1/admin/update-check/import', {
      body: body as unknown as ImportBody,
    })
    if (res.error) {
      if (isForbidden(res.error, res.response)) {
        actionPermissionDenied.value = true
        announceError(t('views.AdminUpdateCheckView.action_permission_denied_title'))
      } else {
        // A verification/digest mismatch is a 400; surface the server detail.
        announceError(t('views.AdminUpdateCheckView.announce_action_failed', { error: formatApiError(res.error) }))
      }
      return
    }
    if (res.data) {
      applyStatus(res.data)
      announceStatus(t('views.AdminUpdateCheckView.announce_imported', { message: res.data.message }))
    }
  } catch (err) {
    announceError(t('views.AdminUpdateCheckView.announce_action_failed', { error: formatApiError(err) }))
  } finally {
    busy.value = false
  }
}

const STATE_LABEL_KEY: Record<UpdateCheckStatus['state'], string> = {
  disabled: 'views.AdminUpdateCheckView.state_disabled',
  unknown: 'views.AdminUpdateCheckView.state_unknown',
  up_to_date: 'views.AdminUpdateCheckView.state_up_to_date',
  update_available: 'views.AdminUpdateCheckView.state_update_available',
}

const STATE_VARIANT: Record<UpdateCheckStatus['state'], 'neutral' | 'success' | 'info'> = {
  disabled: 'neutral',
  unknown: 'neutral',
  up_to_date: 'success',
  update_available: 'info',
}

const stateLabel = computed(() => {
  if (!status.value) return ''
  return t(STATE_LABEL_KEY[status.value.state])
})

const stateVariant = computed(() => (status.value ? STATE_VARIANT[status.value.state] : 'neutral'))

const resultLabel = computed(() => {
  const result = status.value?.last_check_result ?? 'never'
  const key = `views.AdminUpdateCheckView.result_${result}`
  return t(key)
})

/** Severity rank, most severe first. Unknown severities sort last. */
const SEVERITY_RANK: Record<string, number> = {
  critical: 5,
  high: 4,
  medium: 3,
  moderate: 3,
  low: 2,
  informational: 1,
  info: 1,
}

const sortedAdvisories = computed<RenderableAdvisory[]>(() => {
  const advisories = status.value?.advisories ?? []
  return [...advisories]
    .sort(
      (a, b) => (SEVERITY_RANK[b.severity.toLowerCase()] ?? 0) - (SEVERITY_RANK[a.severity.toLowerCase()] ?? 0),
    )
    // The advisory URL is a wire string until it reaches the DOM, so bind only
    // an absolute http(s) URL: a javascript:/data: value must never become a
    // clickable script sink (see lib/safeUrl.ts).
    .map((advisory) => ({ ...advisory, href: safeExternalUrl(advisory.url) }))
})

function severityLabel(severity: string): string {
  const normalised = severity.toLowerCase()
  const known = ['critical', 'high', 'medium', 'low'].includes(normalised)
  if (!known) return severity || t('views.AdminUpdateCheckView.severity_unknown')
  return t(`views.AdminUpdateCheckView.severity_${normalised}`)
}

onMounted(load)
</script>
