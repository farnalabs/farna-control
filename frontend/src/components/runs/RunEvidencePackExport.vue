<template>
  <!-- FAR-3213: export this run's signed, offline-verifiable evidence pack.
       Admin only (audit.manage); the single-run pack is Community tier.
       The exported pack carries the run's recorded events AS-IS - it is not
       evidence-redacted. -->
  <div v-if="canExportEvidencePack" class="my-4">
    <div class="flex flex-wrap items-center gap-2">
      <Button
        variant="secondary"
        :disabled="evidenceExportBusy"
        data-testid="run-detail-export-evidence-pack"
        class="gap-2 whitespace-nowrap"
        @click="exportEvidencePack"
      >
        <LoaderCircle v-if="exportingEvidencePack" aria-hidden="true" class="h-4 w-4 animate-spin" />
        <Download v-else aria-hidden="true" class="h-4 w-4" />
        {{ exportingEvidencePack ? $t('views.RunDetailView.export_evidence_exporting') : $t('views.RunDetailView.export_evidence') }}
      </Button>
      <Button
        variant="ghost"
        :disabled="evidenceExportBusy"
        data-testid="run-detail-download-verification-key"
        class="gap-2 whitespace-nowrap"
        @click="downloadVerificationKey"
      >
        <LoaderCircle v-if="downloadingVerificationKey" aria-hidden="true" class="h-4 w-4 animate-spin" />
        <Download v-else aria-hidden="true" class="h-4 w-4" />
        {{ downloadingVerificationKey ? $t('views.RunDetailView.export_key_downloading') : $t('views.RunDetailView.export_key') }}
      </Button>
    </div>
    <p class="mt-2 text-xs text-muted-foreground">{{ $t('views.RunDetailView.export_evidence_hint') }}</p>
    <!--
      Two PERSISTENT live regions. Each mounts with this block on
      page load and stays empty; only its text changes after an action. A
      region that enters the DOM in the same mutation as its own text is
      silently missed by assistive tech (WCAG 4.1.3), so neither may be
      gated on the message being present.

      `empty:sr-only` is load-bearing: while empty the region stays EXPOSED
      to assistive tech but OUT OF FLOW (no phantom gap). `empty:hidden`
      would compile to display:none and drop it from the accessibility
      tree, reinstating the exact bug. Success/progress is polite; errors
      are assertive.

      The polite region is a native <output>, which carries the status role
      implicitly, so no explicit role="status" is set (SonarCloud Web:S6819
      flags role="status" and wants <output>). `block` keeps the old <p> layout
      (output is inline by default, which would drop the `mt-2` top margin).
    -->
    <output
      aria-live="polite"
      data-testid="run-detail-evidence-export-message"
      class="empty:sr-only mt-2 block text-sm text-success-text"
    >{{ evidenceExportStatus }}</output>
    <!-- FAR-3269: after a successful export, point the auditor at the
         reader-facing verifier walkthrough on farna.dev. -->
    <p v-if="evidencePackExported" class="mt-2 text-sm">
      <a
        href="https://farna.dev/verifier/"
        data-testid="run-detail-evidence-verify-link"
        target="_blank"
        rel="noopener noreferrer"
        class="text-primary underline hover:text-primary/80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {{ $t('views.RunDetailView.export_evidence_verify_link') }}
      </a>
    </p>
    <p
      role="alert"
      aria-live="assertive"
      data-testid="run-detail-evidence-export-error"
      class="empty:sr-only mt-2 text-sm text-destructive"
    >{{ evidenceExportError }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { Download, LoaderCircle } from '@lucide/vue'
import { api } from '@/lib/api/client'
import { useRunSurfacePermissions } from '@/composables/useRunSurfacePermissions'
import Button from '@/components/ui/Button.vue'

const props = defineProps<{
  runId?: string | null
}>()

const { t } = useI18n()
const route = useRoute()
const { canExportEvidencePack } = useRunSurfacePermissions()

// FAR-3213: signed-evidence-pack export state (admin only, Community tier).
// Two SEPARATE persistent regions rather than one message object: a success /
// progress region (polite) and an error region (assertive), both mounted from
// page load so their text change is announced (WCAG 4.1.3).
const exportingEvidencePack = ref(false)
const downloadingVerificationKey = ref(false)
const evidenceExportStatus = ref('')
const evidenceExportError = ref('')
// FAR-3269: true once an evidence pack has downloaded successfully; gates the
// verify-the-exported-pack link to the farna.dev verifier page.
const evidencePackExported = ref(false)
// One operation at a time: either an export or a key download is in flight.
const evidenceExportBusy = computed(() => exportingEvidencePack.value || downloadingVerificationKey.value)

// FAR-3213: download a generated text/BLOB body through an object URL, the same
// mechanism the audit + run-retention exports use.
function downloadTextFile(content: string, filename: string, mime: string) {
  const blob = new Blob([content], { type: mime })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  URL.revokeObjectURL(url)
}

// FAR-3213: export THIS run's signed, offline-verifiable evidence pack. Admin
// only (audit.manage) and Community tier. The pack carries the run's recorded
// events as-is - it is NOT evidence-redacted.
//
// A 503 from the pack route covers TWO causes: a signing-key problem AND a
// database outage. The route's marker substrings ("signing key", "evidence
// signing", "could not sign") distinguish them, so a database outage is not
// misreported as a missing signing key.
const EVIDENCE_SIGNING_MARKERS = ['signing key', 'evidence signing', 'could not sign']

function evidenceErrorDetailText(error: unknown): string {
  if (!error || typeof error !== 'object') return ''
  const detail = (error as { detail?: unknown }).detail
  if (typeof detail === 'string') return detail
  if (detail && typeof detail === 'object') {
    const inner = (detail as { detail?: unknown }).detail
    if (typeof inner === 'string') return inner
  }
  return ''
}

function isEvidenceSigningFailure(error: unknown): boolean {
  const lowered = evidenceErrorDetailText(error).toLowerCase()
  return EVIDENCE_SIGNING_MARKERS.some((marker) => lowered.includes(marker))
}

async function exportEvidencePack() {
  const runId = props.runId || (route.params.id as string)
  if (!runId || evidenceExportBusy.value) return
  exportingEvidencePack.value = true
  evidenceExportStatus.value = ''
  evidenceExportError.value = ''
  evidencePackExported.value = false
  try {
    const res = await api.GET('/api/v1/admin/audit/evidence-pack', {
      params: { query: { run_id: runId } },
    })
    if (res.error || !res.data) {
      const status = res.response?.status
      if (status === 404) {
        evidenceExportError.value = t('views.RunDetailView.export_evidence_run_not_found')
      } else if (status === 503) {
        evidenceExportError.value = isEvidenceSigningFailure(res.error)
          ? t('views.RunDetailView.export_evidence_no_signing_key')
          : t('views.RunDetailView.export_evidence_unavailable')
      } else {
        evidenceExportError.value = t('views.RunDetailView.export_evidence_failed')
      }
      return
    }
    downloadTextFile(JSON.stringify(res.data, null, 2), 'pack.json', 'application/json')
    evidenceExportStatus.value = t('views.RunDetailView.export_evidence_downloaded')
    evidencePackExported.value = true
  } catch {
    evidenceExportError.value = t('views.RunDetailView.export_evidence_failed')
  } finally {
    exportingEvidencePack.value = false
  }
}

// FAR-3213: download the instance's published Ed25519 verification key (public,
// not a secret) so an auditor can verify the pack offline. A 404 means this
// instance has no evidence signing key configured.
async function downloadVerificationKey() {
  if (evidenceExportBusy.value) return
  downloadingVerificationKey.value = true
  evidenceExportStatus.value = ''
  evidenceExportError.value = ''
  try {
    const res = await api.GET('/api/v1/admin/audit/verification-key')
    if (res.error || !res.data) {
      if (res.response?.status === 404) {
        evidenceExportError.value = t('views.RunDetailView.export_key_no_signing_key')
      } else {
        evidenceExportError.value = t('views.RunDetailView.export_key_failed')
      }
      return
    }
    downloadTextFile(res.data.public_key_pem, 'verification-key.pem', 'text/plain;charset=utf-8')
    evidenceExportStatus.value = t('views.RunDetailView.export_key_downloaded')
  } catch {
    evidenceExportError.value = t('views.RunDetailView.export_key_failed')
  } finally {
    downloadingVerificationKey.value = false
  }
}
</script>
