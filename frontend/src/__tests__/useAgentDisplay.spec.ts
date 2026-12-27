import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { useAgentDisplay } from '../composables/useAgentDisplay'

const Host = defineComponent({
  setup() {
    return useAgentDisplay()
  },
  render() {
    return h('div')
  },
})

describe('useAgentDisplay', () => {
  it('renders kind labels for harness and inline agents', () => {
    const wrapper = mount(Host)
    const vm = wrapper.vm as unknown as {
      kindLabel: (value: string | null | undefined) => string
      safePreview: (value: string | null | undefined) => string
    }
    expect(vm.kindLabel('harness')).toBe('Harness')
    expect(vm.kindLabel('inline_llm')).toBe('Inline LLM')
    expect(vm.kindLabel(null)).toBe('Inline LLM')
    wrapper.unmount()
  })

  it('replaces control characters in prompt previews and handles missing text', () => {
    const wrapper = mount(Host)
    const vm = wrapper.vm as unknown as {
      safePreview: (value: string | null | undefined) => string
    }
    expect(vm.safePreview('hello\u0000world\nline')).toBe('hello\uFFFDworld\nline')
    expect(vm.safePreview(null)).toBe('')
    expect(vm.safePreview(undefined)).toBe('')
    wrapper.unmount()
  })
})
