<template>
  <div class="relative mx-auto flex min-h-screen min-h-screen-dvh max-w-md items-center justify-center overflow-x-hidden p-6">
    <div
      aria-hidden="true"
      class="pointer-events-none fixed inset-0 -z-10"
      style="background-image: radial-gradient(circle at 1px 1px, var(--dot-color) 1px, transparent 0); background-size: 32px 32px;"
    />

    <div class="relative w-full space-y-6">
      <div class="text-center">
        <div class="mb-4 flex justify-center">
          <div class="flex h-14 w-14 items-center justify-center rounded-xl bg-primary/10 border border-primary/20">
            <LogoMark :size="32" transparent aria-hidden="true" />
          </div>
        </div>
        <h1 class="text-3xl font-bold tracking-tight" data-testid="setup-title">{{ $t('views.SetupView.title') }}</h1>
        <p class="mt-1 text-muted-foreground">{{ $t('views.SetupView.subtitle') }}</p>
      </div>

      <div v-if="checking" class="text-center text-muted-foreground" data-testid="setup-checking">
        {{ $t('common.loading') }}
      </div>

      <form v-else class="space-y-4 rounded-xl border bg-card p-6 shadow-sm" novalidate @submit.prevent="submit">
        <Field
          v-slot="{ id: fieldId }"
          id="setup-email"
          :label="$t('views.SetupView.email_label')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input
            :id="fieldId"
            v-model="email"
            type="email"
            autocomplete="email"
            required
            :aria-label="$t('views.SetupView.email_label')"
            data-testid="setup-email"
            class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm"
          />
        </Field>

        <Field
          v-slot="{ id: fieldId }"
          id="setup-display-name"
          :label="$t('views.SetupView.display_name_label')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input
            :id="fieldId"
            v-model="displayName"
            type="text"
            autocomplete="name"
            :aria-label="$t('views.SetupView.display_name_label')"
            data-testid="setup-display-name"
            class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm"
          />
        </Field>

        <Field
          v-slot="{ id: fieldId }"
          id="setup-password"
          :label="$t('views.SetupView.password_label')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input
            :id="fieldId"
            v-model="password"
            type="password"
            autocomplete="new-password"
            required
            :aria-label="$t('views.SetupView.password_label')"
            data-testid="setup-password"
            class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm"
          />
        </Field>

        <Field
          v-slot="{ id: fieldId }"
          id="setup-confirm"
          :label="$t('views.SetupView.confirm_label')"
          label-class="block text-sm font-medium mb-1"
        >
          <Input
            :id="fieldId"
            v-model="confirmPassword"
            type="password"
            autocomplete="new-password"
            required
            aria-describedby="setup-requirements"
            :aria-label="$t('views.SetupView.confirm_label')"
            data-testid="setup-confirm"
            class="w-full px-3 py-2 border border-input bg-background rounded-lg text-sm"
          />
        </Field>

        <ul id="setup-requirements" class="space-y-1 text-xs text-muted-foreground list-disc pl-4">
          <li>{{ $t('views.SetupView.requirement_length') }}</li>
          <li>{{ $t('views.SetupView.requirement_mixed') }}</li>
        </ul>

        <ErrorAlert
          v-if="error"
          :message="error"
          :retryable="false"
          role="alert"
          data-testid="setup-error"
        />

        <Button
          type="submit"
          variant="primary"
          :disabled="loading"
          data-testid="setup-submit"
          class="w-full px-4 py-2 rounded-lg bg-primary text-primary-foreground text-sm font-medium disabled:opacity-50 transition-colors hover:bg-primary/90"
        >
          {{ loading ? $t('views.SetupView.submitting_button') : $t('views.SetupView.submit_button') }}
        </Button>
      </form>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import Button from '../components/ui/Button.vue'
import Field from '../components/ui/Field.vue'
import Input from '../components/ui/Input.vue'
import LogoMark from '../components/LogoMark.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import { passwordRuleKey, validatePasswordClient } from '../lib/passwordRules'
import { setAccessToken } from '../lib/api/client'
import { setMustChangePassword } from '../lib/mustChangePassword'
import { createFirstAdmin, fetchSetupStatus, SetupRequestError } from '../lib/api/setup'

const { t } = useI18n()
const router = useRouter()

const checking = ref(true)
const email = ref('')
const displayName = ref('')
const password = ref('')
const confirmPassword = ref('')
const error = ref('')
const loading = ref(false)

/**
 * Direct navigation must not show a first-admin form on an instance that
 * already has one, nor on a client the server would refuse (a proxy). The
 * router guard normally decides this; this is the view's own defence for a
 * stale cache or a deep link.
 */
onMounted(async () => {
  const status = await fetchSetupStatus()
  if (!status.requires_setup || !status.setup_allowed) {
    await router.replace('/login')
    return
  }
  checking.value = false
})

function clientValidation(): string {
  const ruleCode = validatePasswordClient(password.value)
  if (ruleCode) return t(passwordRuleKey(ruleCode))
  if (password.value !== confirmPassword.value) return t('views.SetupView.mismatch_error')
  return ''
}

async function submit() {
  error.value = ''
  const preError = clientValidation()
  if (preError) {
    error.value = preError
    return
  }
  loading.value = true
  try {
    await createFirstAdmin({
      email: email.value.trim(),
      password: password.value,
      display_name: displayName.value.trim() || null,
    })
    await signIn()
    await router.push('/')
  } catch (err: unknown) {
    // The setup slot was taken between load and submit: the account exists, so
    // the operator signs in normally instead of retrying a one-shot form.
    if (err instanceof SetupRequestError && err.status === 409) {
      await router.replace('/login')
      return
    }
    error.value = err instanceof Error && err.message ? err.message : t('views.SetupView.failed')
  } finally {
    loading.value = false
  }
}

/** Sign in with the credentials we just created, through the normal login route. */
async function signIn(): Promise<void> {
  const res = await fetch('/api/v1/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email: email.value.trim(), password: password.value }),
  })
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    throw new Error(body.detail || t('views.SetupView.sign_in_failed'))
  }
  const data = await res.json()
  setAccessToken(data.access_token)
  setMustChangePassword(data.must_change_password === true)
}
</script>
