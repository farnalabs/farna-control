<template>
  <div class="min-h-screen min-h-screen-dvh flex items-center justify-center bg-background px-4 py-10">
    <div class="w-full max-w-md rounded-xl border border-border bg-card p-6 shadow-sm">
      <h1 class="text-xl font-semibold">{{ $t('views.AcceptInviteView.title') }}</h1>
      <p class="mt-1 text-sm text-muted-foreground">{{ $t('views.AcceptInviteView.subtitle') }}</p>

      <!--
        No invite token in the URL fragment: nothing to retry — the user must
        open a fresh invite link.
      -->
      <ErrorAlert
        v-if="missingToken"
        :message="$t('views.AcceptInviteView.missing_token')"
        :retryable="false"
        class="mt-4"
        role="alert"
        data-testid="accept-invite-missing-token"
      />

      <Notice
        v-else-if="success"
        variant="success"
        live="polite"
        :icon="false"
        data-testid="accept-invite-success"
        class="mt-5 text-sm"
      >
        {{ successMessage }}
      </Notice>

      <!--
        The link carried a token: ask the server whether it is still usable
        before showing a password form the user cannot submit. The reserved
        height keeps the common valid case from jumping the layout.
      -->
      <div
        v-else-if="inviteState === 'checking'"
        class="mt-5 min-h-[20rem] flex items-center justify-center text-sm text-muted-foreground animate-pulse"
        aria-live="polite"
        aria-busy="true"
        data-testid="accept-invite-checking"
      >
        {{ $t('views.AcceptInviteView.checking') }}
      </div>

      <!-- Terminal states: the link cannot be used, so no password form. -->
      <ErrorAlert
        v-else-if="inviteState === 'expired'"
        :message="$t('views.AcceptInviteView.expired')"
        :retryable="false"
        class="mt-4"
        role="alert"
        data-testid="accept-invite-expired"
      />

      <ErrorAlert
        v-else-if="inviteState === 'used'"
        :retryable="false"
        class="mt-4"
        role="alert"
        data-testid="accept-invite-used"
      >
        <p>{{ $t('views.AcceptInviteView.used') }}</p>
        <router-link to="/login" data-testid="accept-invite-sign-in" class="mt-2 inline-block underline">
          {{ $t('views.AcceptInviteView.sign_in') }}
        </router-link>
      </ErrorAlert>

      <ErrorAlert
        v-else-if="inviteState === 'revoked'"
        :message="$t('views.AcceptInviteView.revoked')"
        :retryable="false"
        class="mt-4"
        role="alert"
        data-testid="accept-invite-revoked"
      />

      <ErrorAlert
        v-else-if="inviteState === 'not_found'"
        :message="$t('views.AcceptInviteView.not_found')"
        :retryable="false"
        class="mt-4"
        role="alert"
        data-testid="accept-invite-not-found"
      />

      <form v-else class="mt-5 space-y-4" novalidate @submit.prevent="submit">
        <p
          v-if="invitedSummary"
          class="text-sm text-muted-foreground"
          data-testid="accept-invite-valid-summary"
        >
          {{ invitedSummary }}
        </p>
        <Field
          id="accept-invite-password"
          :label="$t('views.AcceptInviteView.password_label')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input
            v-model="password"
            type="password"
            autocomplete="new-password"
            required
            :aria-invalid="!!error"
            data-testid="accept-invite-password"
            class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm"
          />
        </Field>
        <Field
          id="accept-invite-confirm"
          :label="$t('views.AcceptInviteView.confirm_label')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input
            v-model="confirmPassword"
            type="password"
            autocomplete="new-password"
            required
            aria-describedby="accept-invite-requirements"
            data-testid="accept-invite-confirm"
            class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm"
          />
        </Field>
        <ul id="accept-invite-requirements" class="space-y-1 text-xs text-muted-foreground list-disc pl-4">
          <li>{{ $t('views.AcceptInviteView.requirement_length') }}</li>
          <li>{{ $t('views.AcceptInviteView.requirement_mixed') }}</li>
        </ul>
        <!--
          Client-validation or submit failure: the user corrects the password
          fields and submits again; no Retry is offered.
        -->
        <ErrorAlert
          v-if="error"
          :message="error"
          :retryable="false"
          role="alert"
          data-testid="accept-invite-error"
        />
        <Button
          type="submit"
          variant="primary"
          :disabled="loading"
          data-testid="accept-invite-submit"
          class="w-full px-4 py-2 rounded-lg bg-primary text-primary-foreground text-sm font-medium disabled:opacity-50 transition-colors hover:bg-primary/90"
        >
          {{ loading ? $t('views.AcceptInviteView.submitting_button') : $t('views.AcceptInviteView.submit_button') }}
        </Button>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { useApi } from '../composables/useApi'
import { api } from '../lib/api/client'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import Button from '../components/ui/Button.vue'
import { passwordRuleKey, validatePasswordClient } from '../lib/passwordRules'

const { t } = useI18n()
const router = useRouter()
const { post } = useApi()

const password = ref('')
const confirmPassword = ref('')
const error = ref('')
const loading = ref(false)
const success = ref(false)
// Branch (d): the invited email already has a local account with a password.
const usedExistingAccount = ref(false)

// The one-time invite token is delivered in the URL FRAGMENT (#token=...) —
// never the query string — so it is not sent to the server nor leaked via
// Referer/access logs (same convention as ModelBackendSetupView). Strip it
// from the address bar / history so the secret does not linger.
const tokenFromFragment = readFragmentToken()
if (tokenFromFragment) {
  history.replaceState(null, '', window.location.pathname + window.location.search)
}
const inviteToken = ref(tokenFromFragment)

function readFragmentToken(): string {
  const token = new URLSearchParams(window.location.hash.slice(1)).get('token')
  return token ?? ''
}

const missingToken = computed(() => inviteToken.value === '')

// The link's usability is decided by the server, not by the presence of a
// token: an invite can be expired, already used, revoked or unknown. 'checking'
// is the in-flight state; 'valid' also covers an inconclusive validate response
// (see checkInvite) so a transient failure never locks a valid invite out.
type InviteState = 'checking' | 'valid' | 'expired' | 'used' | 'revoked' | 'not_found'

const inviteState = ref<InviteState>('checking')
const invitedEmail = ref('')
const invitedOrganisation = ref('')

const invitedSummary = computed(() =>
  invitedEmail.value && invitedOrganisation.value
    ? t('views.AcceptInviteView.valid_summary', {
        email: invitedEmail.value,
        organisation: invitedOrganisation.value,
      })
    : '',
)

async function checkInvite() {
  if (missingToken.value) return
  try {
    // Typed against the generated OpenAPI schema, so a wire-shape drift
    // (`organisation_name` vs camelCase) fails at compile time rather than at
    // runtime.
    const { data } = await api.POST('/api/v1/auth/accept-invite/validate', {
      body: { token: inviteToken.value },
    })
    if (!data) {
      // A non-2xx (e.g. 5xx) leaves `data` undefined; treat it as inconclusive
      // and fall through to the password form rather than inventing a state.
      inviteState.value = 'valid'
      return
    }
    switch (data.state) {
      case 'expired':
      case 'used':
      case 'revoked':
      case 'not_found':
        inviteState.value = data.state
        break
      case 'valid':
        invitedEmail.value = data.email ?? ''
        invitedOrganisation.value = data.organisation_name ?? ''
        inviteState.value = 'valid'
        break
    }
  } catch {
    // Network error, timeout or a rejected call: show the password form.
    // A transient failure must never lock someone out of a valid invitation,
    // and it is not a page error, so nothing is surfaced here.
    inviteState.value = 'valid'
  }
}

onMounted(checkInvite)

const successMessage = computed(() =>
  usedExistingAccount.value ? t('views.AcceptInviteView.existing_success_message') : t('views.AcceptInviteView.success_message'),
)

function clientValidation(): string {
  const ruleCode = validatePasswordClient(password.value)
  if (ruleCode) {
    return t(passwordRuleKey(ruleCode))
  }
  if (password.value !== confirmPassword.value) {
    return t('views.AcceptInviteView.mismatch_error')
  }
  return ''
}

let redirectTimer: ReturnType<typeof setTimeout> | null = null

async function submit() {
  error.value = ''
  const preError = clientValidation()
  if (preError) {
    error.value = preError
    return
  }
  loading.value = true
  try {
    const resp = await post<{ detail: string; existing_account?: boolean }>('/api/v1/auth/accept-invite', {
      token: inviteToken.value,
      password: password.value,
    })
    // Defer any auth-state flip until after this announce window: there is no
    // session here, so simply show the confirmation then navigate to /login.
    usedExistingAccount.value = resp.existing_account === true
    success.value = true
    redirectTimer = setTimeout(() => {
      redirectTimer = null
      void router.replace('/login')
    }, 1600)
  } catch (e: unknown) {
    error.value = e instanceof Error && e.message ? e.message : t('views.AcceptInviteView.invalid_token_error')
  } finally {
    loading.value = false
  }
}

onBeforeUnmount(() => {
  if (redirectTimer) clearTimeout(redirectTimer)
})
</script>
