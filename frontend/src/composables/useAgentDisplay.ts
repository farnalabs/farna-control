import { useI18n } from 'vue-i18n'

export function useAgentDisplay() {
  const { t } = useI18n()

  function kindLabel(value: string | null | undefined): string {
    return value === 'harness'
      ? t('views.AgentsListView.harness_kind')
      : t('views.AgentsListView.inline_llm')
  }

  function safePreview(value: string | null | undefined): string {
    return (value ?? '').replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, '\uFFFD')
  }

  return { kindLabel, safePreview }
}
