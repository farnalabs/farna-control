<template>
  <div>
    <label for="checkeditorview-backing-vendor" class="mb-1 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.decisionVendor') }}</label>
    <Input
      id="checkeditorview-backing-vendor"
      v-model="vendor"
      type="text"
      data-testid="check-editor-backing-vendor"
      class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      :placeholder="$t('views.CheckEditorView.judging.decisionVendorPlaceholder')"
    />
    <label for="checkeditorview-backing-model-class" class="mb-1 mt-2 block text-sm font-medium">{{ $t('views.CheckEditorView.judging.decisionModelClass') }}</label>
    <Input
      id="checkeditorview-backing-model-class"
      v-model="modelClass"
      type="text"
      data-testid="check-editor-backing-model-class"
      class="w-full rounded-lg border border-input bg-background px-3 py-2 font-mono text-xs ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      :placeholder="$t('views.CheckEditorView.judging.decisionModelClassPlaceholder')"
    />
    <Checkbox
      id="checkeditorview-backing-hosted-egress"
      v-model="hostedEgressOptIn"
      class="mt-3 flex items-start gap-2 text-xs"
      control-class="accent-primary"
      data-testid="check-editor-backing-hosted-egress"
      aria-describedby="checkeditorview-backing-hosted-egress-disclosure"
      :aria-label="$t('views.CheckEditorView.judging.hostedEgressOptInAria')"
    >
      <span>{{ $t('views.CheckEditorView.judging.hostedEgressOptIn') }}</span>
    </Checkbox>
    <p
      id="checkeditorview-backing-hosted-egress-disclosure"
      class="mt-1 text-xs text-muted-foreground"
      data-testid="check-editor-backing-hosted-egress-disclosure"
    >
      {{ $t('views.CheckEditorView.judging.hostedEgressDisclosure') }}
    </p>
  </div>
</template>

<script setup lang="ts">
import Input from '../ui/Input.vue'
import Checkbox from '../ui/Checkbox.vue'

const vendor = defineModel<string>('vendor', { required: true })
const modelClass = defineModel<string>('modelClass', { required: true })
const hostedEgressOptIn = defineModel<boolean>('hostedEgressOptIn', { required: true })
</script>
