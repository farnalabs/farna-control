import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import { useRoute } from 'vue-router'

// FAR-3213: component-level coverage for the run-detail evidence-pack export
// controls. The RunDetailView suite exercises the happy path, the 404 and the
// two 503 variants; these tests pin the remaining handler branches directly at
// the component boundary — the generic (non-404/503) error and thrown-network
// paths, the nested/shape variations of the error `detail` payload, the missing
// run-id and in-flight guards, and the verification-key generic/thrown errors.

const getMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))
vi.mock('@/composables/useRunSurfacePermissions', () => ({
  useRunSurfacePermissions: () => ({ canExportEvidencePack: true }),
}))

import RunEvidencePackExport from './RunEvidencePackExport.vue'

const EXPORT_URL = '/api/v1/admin/audit/evidence-pack'
const KEY_URL = '/api/v1/admin/audit/verification-key'

const PACK = {
  pack_version: '1',
  manifest: { run_ids: ['test-run-id'] },
  signature: { algorithm: 'ed25519', value: 'sig' },
  verification_key: { public_key_pem: 'PEM' },
  files: {},
}
const KEY = {
  algorithm: 'ed25519',
  public_key_pem: '-----BEGIN PUBLIC KEY-----\nKEY\n-----END PUBLIC KEY-----\n',
  key_id: 'abc123',
}

// `useRoute` is mocked globally in the test setup; override its return value per
// test so we can drive both a real run id and the missing-id guard.
const useRouteMock = useRoute as unknown as { mockReturnValue: (value: unknown) => void }

const originalCreate = URL.createObjectURL
const originalRevoke = URL.revokeObjectURL

let clickedDownloads: string[]
let clickSpy: ReturnType<typeof vi.spyOn>
let createObjectURLSpy: ReturnType<typeof vi.fn>
let revokeObjectURLSpy: ReturnType<typeof vi.fn>

function exportButton(wrapper: ReturnType<typeof mount>) {
  return wrapper.find('[data-testid="run-detail-export-evidence-pack"]')
}
function keyButton(wrapper: ReturnType<typeof mount>) {
  return wrapper.find('[data-testid="run-detail-download-verification-key"]')
}
function statusText(wrapper: ReturnType<typeof mount>) {
  return wrapper.find('[data-testid="run-detail-evidence-export-message"]').text()
}
function errorText(wrapper: ReturnType<typeof mount>) {
  return wrapper.find('[data-testid="run-detail-evidence-export-error"]').text()
}
function verifyLink(wrapper: ReturnType<typeof mount>) {
  return wrapper.find('[data-testid="run-detail-evidence-verify-link"]')
}

beforeEach(() => {
  getMock.mockReset()
  useRouteMock.mockReturnValue({ params: { id: 'test-run-id' } })
  clickedDownloads = []
  createObjectURLSpy = vi.fn(() => 'blob:mock-url')
  revokeObjectURLSpy = vi.fn()
  URL.createObjectURL = createObjectURLSpy as unknown as typeof URL.createObjectURL
  URL.revokeObjectURL = revokeObjectURLSpy as unknown as typeof URL.revokeObjectURL
  // Record the generated anchor's download name without replacing
  // document.createElement (which Vue relies on for real <a> nodes).
  clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    clickedDownloads.push(this.download)
  })
})

afterEach(() => {
  clickSpy.mockRestore()
  URL.createObjectURL = originalCreate
  URL.revokeObjectURL = originalRevoke
})

describe('RunEvidencePackExport', () => {
  it('exports the pack as pack.json on success', async () => {
    getMock.mockResolvedValue({ data: PACK, error: undefined })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(clickedDownloads).toStrictEqual(['pack.json'])
    expect(statusText(wrapper)).toContain('Evidence pack downloaded')
    expect(errorText(wrapper)).toBe('')
    wrapper.unmount()
  })

  it('does not show the verifier link before a pack is exported', () => {
    const wrapper = mount(RunEvidencePackExport)

    expect(verifyLink(wrapper).exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the verifier link in the success state after exporting a pack', async () => {
    getMock.mockResolvedValue({ data: PACK, error: undefined })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    const link = verifyLink(wrapper)
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('https://farna.dev/verifier/')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
    expect(link.text()).toContain('Verify the exported pack')
    wrapper.unmount()
  })

  it('does not show the verifier link when the export fails', async () => {
    getMock.mockResolvedValue({ data: null, error: { detail: 'boom' }, response: { status: 500 } })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(verifyLink(wrapper).exists()).toBe(false)
    wrapper.unmount()
  })

  it('downloads the verification key on success', async () => {
    getMock.mockResolvedValue({ data: KEY, error: undefined })
    const wrapper = mount(RunEvidencePackExport)

    await keyButton(wrapper).trigger('click')
    await flushPromises()

    expect(clickedDownloads).toStrictEqual(['verification-key.pem'])
    expect(statusText(wrapper)).toContain('Verification key downloaded')
    expect(errorText(wrapper)).toBe('')
    wrapper.unmount()
  })

  it('shows the generic failure message for a non-404/503 export error', async () => {
    getMock.mockResolvedValue({ data: null, error: { detail: 'boom' }, response: { status: 500 } })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('Failed to export the evidence pack')
    expect(createObjectURLSpy).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows the generic failure message when the export request throws', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('Failed to export the evidence pack')
    wrapper.unmount()
  })

  it('treats a 503 with no detail as temporarily unavailable, not a signing failure', async () => {
    // `error` is undefined -> the non-object early return of the detail reader.
    getMock.mockResolvedValue({ data: null, error: undefined, response: { status: 503 } })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('temporarily unavailable')
    expect(errorText(wrapper)).not.toContain('evidence signing key')
    wrapper.unmount()
  })

  it('reads a nested { detail: { detail } } object to detect a signing 503', async () => {
    getMock.mockResolvedValue({
      data: null,
      error: { detail: { detail: 'No evidence signing key configured.' } },
      response: { status: 503 },
    })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('no evidence signing key configured')
    wrapper.unmount()
  })

  it('ignores a nested detail whose inner value is not a string', async () => {
    getMock.mockResolvedValue({ data: null, error: { detail: { detail: 42 } }, response: { status: 503 } })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('temporarily unavailable')
    wrapper.unmount()
  })

  it('ignores a non-object, truthy detail value', async () => {
    getMock.mockResolvedValue({ data: null, error: { detail: 42 }, response: { status: 503 } })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('temporarily unavailable')
    wrapper.unmount()
  })

  it('ignores a falsy detail value', async () => {
    getMock.mockResolvedValue({ data: null, error: { detail: null }, response: { status: 503 } })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('temporarily unavailable')
    wrapper.unmount()
  })

  it('does nothing when there is no run id to export', async () => {
    useRouteMock.mockReturnValue({ params: {} })
    getMock.mockResolvedValue({ data: PACK, error: undefined })
    const wrapper = mount(RunEvidencePackExport)

    await exportButton(wrapper).trigger('click')
    await flushPromises()

    expect(getMock).not.toHaveBeenCalled()
    expect(createObjectURLSpy).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('ignores a key download while an export is already in flight', async () => {
    let resolvePack: (value: unknown) => void = () => {}
    const deferred = new Promise((resolve) => {
      resolvePack = resolve
    })
    getMock.mockImplementation((url: string) =>
      url === EXPORT_URL ? deferred : Promise.resolve({ data: null, error: undefined }),
    )
    const wrapper = mount(RunEvidencePackExport)

    // Dispatch both clicks before Vue flushes the now-disabled attribute: the
    // export starts (busy) and the key click still reaches its handler, which
    // must return early on the in-flight guard.
    void exportButton(wrapper).trigger('click')
    void keyButton(wrapper).trigger('click')
    await nextTick()

    expect(getMock.mock.calls.some((call) => call[0] === KEY_URL)).toBe(false)

    resolvePack({ data: PACK, error: undefined })
    await flushPromises()
    wrapper.unmount()
  })

  it('shows the generic failure message for a non-404 verification-key error', async () => {
    getMock.mockResolvedValue({ data: null, error: { detail: 'boom' }, response: { status: 500 } })
    const wrapper = mount(RunEvidencePackExport)

    await keyButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('Failed to download the verification key')
    expect(createObjectURLSpy).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows the generic failure message when the verification-key request throws', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const wrapper = mount(RunEvidencePackExport)

    await keyButton(wrapper).trigger('click')
    await flushPromises()

    expect(errorText(wrapper)).toContain('Failed to download the verification key')
    wrapper.unmount()
  })
})
