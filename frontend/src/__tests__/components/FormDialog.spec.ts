import { describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import Dialog from 'primevue/dialog'

import FormDialog from '../../components/shared/FormDialog.vue'
import Button from '../../components/ui/Button.vue'

function mountDialog(props: Record<string, unknown> = {}) {
  return mount(FormDialog, {
    props: { open: true, title: 'Confirm action', ...props },
    global: {
      stubs: {
        Dialog: {
          props: ['visible'],
          template: '<div v-if="visible"><slot name="header" /><slot /><slot name="footer" /></div>',
        },
        Button: {
          props: ['disabled', 'loading'],
          template: '<button :disabled="disabled" :data-loading="loading"><slot /></button>',
        },
      },
    },
  })
}

describe('FormDialog', () => {
  it('renders normal confirm text', () => {
    expect(mountDialog({ confirmText: 'Delete' }).findAll('button')[1].text()).toBe('Delete')
  })

  it('renders loading text while confirming', () => {
    const button = mountDialog({ confirmText: 'Delete', confirmLoadingText: 'Deleting...', loading: true }).findAll('button')[1]
    expect(button.text()).toBe('Deleting...')
    expect((button.element as HTMLButtonElement).disabled).toBe(true)
  })

  it('falls back to confirm text when loading text is omitted', () => {
    expect(mountDialog({ confirmText: 'Delete', loading: true }).findAll('button')[1].text()).toBe('Delete')
  })

  it('disables confirmation when explicitly disabled', () => {
    expect((mountDialog({ confirmText: 'Delete', confirmDisabled: true }).findAll('button')[1].element as HTMLButtonElement).disabled).toBe(true)
  })

  it('falls back to the localized confirm label when no confirm text is given', () => {
    expect(mountDialog().findAll('button')[1].text()).toBe('Confirm')
  })

  it('falls back to the localized confirm label while loading when no texts are given', () => {
    expect(mountDialog({ loading: true }).findAll('button')[1].text()).toBe('Confirm')
  })
})

describe('FormDialog footer (shared Button primitive)', () => {
  function mountWithRealButton(props: Record<string, unknown> = {}) {
    return mount(FormDialog, {
      props: { open: true, title: 'Confirm action', ...props },
      global: {
        mocks: { $t: (key: string) => key },
        stubs: {
          Dialog: {
            props: ['visible'],
            template: '<div v-if="visible"><slot name="header" /><slot /><slot name="footer" /></div>',
          },
        },
      },
    })
  }

  it('renders the dialog footer with the shared Button primitive', () => {
    const buttons = mountWithRealButton({ confirmText: 'Delete', confirmSeverity: 'danger' }).findAllComponents(Button)

    expect(buttons).toHaveLength(2)
    // Cancel is the secondary variant, which the primitive renders outlined.
    expect(buttons[0].classes()).toContain('p-button-secondary')
    expect(buttons[0].classes()).toContain('p-button-outlined')
    // Confirm is the danger variant, which the primitive renders solid.
    expect(buttons[1].classes()).toContain('p-button-danger')
  })

  it('keeps a secondary confirm solid as it rendered before the migration', () => {
    const confirm = mountWithRealButton({ confirmText: 'Save', confirmSeverity: 'secondary' }).findAllComponents(Button)[1]

    expect(confirm.classes()).toContain('p-button-secondary')
    expect(confirm.classes()).not.toContain('p-button-outlined')
  })
})

describe('FormDialog accessible name (real PrimeVue Dialog)', () => {
  it('names the dialog after its title via a resolvable aria-labelledby target', async () => {
    const wrapper = mount(FormDialog, {
      attachTo: document.body,
      props: { open: true, title: 'Create Lifecycle Map' },
      global: { mocks: { $t: (key: string) => key } },
    })
    await flushPromises()

    const dialog = document.body.querySelector<HTMLElement>('[role="dialog"]')
    expect(dialog).not.toBeNull()

    const labelledBy = dialog!.getAttribute('aria-labelledby')
    expect(labelledBy).toBeTruthy()

    const label = document.getElementById(labelledBy!)
    expect(label).not.toBeNull()
    expect(label!.textContent).toContain('Create Lifecycle Map')

    wrapper.unmount()
    document.querySelectorAll('.p-dialog-mask').forEach((el) => el.remove())
  })
})

describe('FormDialog loading close-guard', () => {
  function mountReal(props: Record<string, unknown> = {}) {
    return mount(FormDialog, {
      attachTo: document.body,
      props: { open: true, title: 'Create Org', ...props },
      global: { mocks: { $t: (key: string) => key } },
    })
  }

  function cleanup(wrapper: ReturnType<typeof mountReal>): void {
    wrapper.unmount()
    document.querySelectorAll('.p-dialog-mask').forEach((el) => el.remove())
  }

  it('disables every dismiss affordance while a submit is in flight', async () => {
    const wrapper = mountReal({ loading: true })
    await flushPromises()

    const dialog = wrapper.findComponent(Dialog)
    expect(dialog.props('closable')).toBe(false)
    expect(dialog.props('closeOnEscape')).toBe(false)
    expect(dialog.props('dismissableMask')).toBe(false)

    cleanup(wrapper)
  })

  it('ignores a dismiss request while loading and honours one afterwards', async () => {
    const wrapper = mountReal({ loading: true })
    await flushPromises()

    const dialog = wrapper.findComponent(Dialog)
    dialog.vm.$emit('update:visible', false)
    await flushPromises()
    expect(wrapper.emitted('update:open')).toBeUndefined()

    await wrapper.setProps({ loading: false })
    await flushPromises()
    expect(dialog.props('closable')).toBe(true)
    expect(dialog.props('closeOnEscape')).toBe(true)
    expect(dialog.props('dismissableMask')).toBe(true)

    dialog.vm.$emit('update:visible', false)
    await flushPromises()
    expect(wrapper.emitted('update:open')).toEqual([[false]])

    cleanup(wrapper)
  })

  it('cannot be dismissed by the mask or the close control while loading, and can afterwards', async () => {
    const loadingWrapper = mountReal({ loading: true })
    await flushPromises()

    const loadingMask = document.body.querySelector<HTMLElement>('.p-dialog-mask')
    expect(loadingMask).not.toBeNull()
    loadingMask!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    loadingMask!.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
    await flushPromises()
    expect(loadingWrapper.emitted('update:open')).toBeUndefined()
    cleanup(loadingWrapper)

    const idleWrapper = mountReal({ loading: false })
    await flushPromises()

    const idleMask = document.body.querySelector<HTMLElement>('.p-dialog-mask')
    expect(idleMask).not.toBeNull()
    idleMask!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    idleMask!.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
    await flushPromises()
    expect(idleWrapper.emitted('update:open')).toEqual([[false]])
    cleanup(idleWrapper)
  })
})

describe('FormDialog drag disabled (FAR-3333)', () => {
  // PrimeVue Dialog defaults to draggable and its header mousedown handler
  // dereferences the container template ref. Vue clears that ref when the
  // dialog starts leaving while the header stays mounted for the leave
  // transition, so a mousedown on the leaving header threw
  // "Cannot read properties of null (reading 'style')". FormDialog must opt
  // out of the drag behaviour so the handler never touches the cleared ref.
  it('does not enable PrimeVue drag and stays inert when the container ref is cleared on a header mousedown', async () => {
    const errors: unknown[] = []
    const wrapper = mount(FormDialog, {
      attachTo: document.body,
      props: { open: true, title: 'Create Guardrail' },
      global: {
        mocks: { $t: (key: string) => key },
        config: { errorHandler: (err: unknown) => { errors.push(err) } },
      },
    })
    await flushPromises()

    const dialog = wrapper.findComponent(Dialog)

    // Simulate Vue clearing the container ref at the start of the leave
    // transition while the header is still in the DOM.
    ;(dialog.vm as unknown as { containerRef: (el: HTMLElement | null) => void }).containerRef(null)
    const header = document.body.querySelector<HTMLElement>('.p-dialog-header')
    expect(header).not.toBeNull()
    header!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }))
    await flushPromises()

    expect(errors).toEqual([])
    expect(dialog.props('draggable')).toBe(false)

    wrapper.unmount()
    document.querySelectorAll('.p-dialog-mask').forEach((el) => el.remove())
  })
})
