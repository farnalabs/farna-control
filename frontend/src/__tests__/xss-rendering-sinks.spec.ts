/**
 * Security regression suite: HTML-injection sinks.
 *
 * Every surface in the app that turns machine- or agent-produced text into DOM
 * nodes is mounted here with a hostile value carrying a unique sentinel. Each
 * test asserts the injected NODE (img/script/svg/iframe) is absent - i.e. the
 * payload is rendered as inert text, not markup. A failure here is a proven
 * XSS, not a style opinion.
 *
 * Sinks covered:
 *   - AssistantChat markdown renderer (agent/model output) via v-html
 *   - AssistantChat input-highlight overlay (user input) via v-html
 *   - AdminNodeCategoriesView icon cell via v-html (whitelisted SVG map)
 *   - KnownFixesPanel link (wire-supplied URL bound to href)
 *   - ErrorAlert (server error text)
 *   - PrimeVue Tooltip directive (innerHTML in the installed library)
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'
import PrimeVue from 'primevue/config'
import Tooltip from 'primevue/tooltip'

// ---------------------------------------------------------------------------
// AssistantChat module mocks (mirrors AssistantChat.spec.ts)
// ---------------------------------------------------------------------------
vi.mock('@/lib/api/client', () => ({
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer mock-token' })),
  api: {
    POST: vi.fn(() => Promise.resolve({ error: null, data: {} })),
    GET: vi.fn(() => Promise.resolve({ error: null, data: { items: [] } })),
    PATCH: vi.fn(() => Promise.resolve({ error: null, data: {} })),
    DELETE: vi.fn(() => Promise.resolve({ error: null, data: {} })),
  },
}))

vi.mock('@/composables/useAssistantStream', () => ({
  useAssistantStream: vi.fn(() => ({
    connectStream: vi.fn(() => Promise.resolve()),
    disconnectStream: vi.fn(() => Promise.resolve()),
    connected: { value: false },
  })),
}))

vi.mock('vue-echarts', () => ({
  default: { name: 'VChart', props: ['option'], template: '<div class="vchart-stub" />' },
}))
vi.mock('echarts', () => ({ default: {} }))

import AssistantChat from '../components/assistant/AssistantChat.vue'
import { useAssistantStore } from '../composables/useAssistantStore'
import AdminNodeCategoriesView from '../views/AdminNodeCategoriesView.vue'
import KnownFixesPanel from '../components/shared/KnownFixesPanel.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import { safeExternalUrl, safeInternalPath } from '../lib/safeUrl'

// Unique sentinels. If any of these appears as an ELEMENT, the sink executes
// attacker-controlled markup.
const PAYLOADS = {
  img: '<img src=x onerror="window.__xss_img=1">',
  svg: '</script><svg onload="window.__xss_svg=1"></svg>',
  iframe: '<iframe srcdoc="<script>window.__xss_iframe=1</script>"></iframe>',
}

function assertNoInjectedNode(root: Element | null | undefined, label: string) {
  expect(root, `${label}: expected a rendered root`).toBeTruthy()
  const el = root as Element
  expect(el.querySelector('img'), `${label}: injected <img>`).toBeNull()
  expect(el.querySelector('svg'), `${label}: injected <svg>`).toBeNull()
  expect(el.querySelector('iframe'), `${label}: injected <iframe>`).toBeNull()
  expect(el.querySelector('script'), `${label}: injected <script>`).toBeNull()
}

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.restoreAllMocks()
})

// ---------------------------------------------------------------------------
// 1. AssistantChat markdown renderer - agent/model output
// ---------------------------------------------------------------------------
describe('AssistantChat markdown renderer escapes hostile markup', () => {
  function mountChatWithAssistantText(text: string) {
    const store = useAssistantStore()
    store.activeSessionId = 'session-xss'
    store.appendToken(text)
    return mount(AssistantChat, { props: { assistantOnly: false } })
  }

  it.each(Object.entries(PAYLOADS))('does not inject %s as an element', (_name, payload) => {
    const wrapper = mountChatWithAssistantText(payload)
    const markdown = wrapper.find('.assistant-markdown')
    expect(markdown.exists()).toBe(true)
    assertNoInjectedNode(markdown.element, `markdown(${_name})`)
    // and the payload is still visible to the user as inert text
    expect(markdown.text()).toContain(payload)
  })

  it('does not inject markup inside a fenced code block (content or language)', () => {
    const wrapper = mountChatWithAssistantText(
      '```<img src=x onerror="window.__xss_code=1">\n</script><svg onload="window.__xss_code=1"></svg>\n```',
    )
    assertNoInjectedNode(wrapper.find('.assistant-markdown').element, 'fenced-code')
  })

  it('does not inject markup inside inline code, headings, bold or list items', () => {
    const wrapper = mountChatWithAssistantText(
      '# <img src=x onerror="window.__xss_h=1">\n' +
        '- </script><svg onload="window.__xss_li=1"></svg>\n' +
        '**<iframe srcdoc="<script>window.__xss_b=1</script>"></iframe>**\n' +
        '`<img src=x onerror="window.__xss_ic=1">`',
    )
    assertNoInjectedNode(wrapper.find('.assistant-markdown').element, 'mixed-markdown')
  })

  it('does not inject markup typed into the composer highlight overlay', async () => {
    const store = useAssistantStore()
    store.activeSessionId = 'session-xss'
    const wrapper = mount(AssistantChat, { props: { assistantOnly: false } })
    await wrapper.find('.assistant-input').setValue(PAYLOADS.img)
    const highlight = wrapper.find('.assistant-input-highlight')
    expect(highlight.exists()).toBe(true)
    assertNoInjectedNode(highlight.element, 'composer-highlight')
    expect(highlight.text()).toContain('<img src=x onerror=')
  })

  it('refuses a dangerous deep_link from a persisted analytics tool result', () => {
    const store = useAssistantStore()
    store.activeSessionId = 'session-xss'
    store.appendToolCall({
      tool_call_id: 'tc-xss',
      tool_name: 'query_analytics',
      success: true,
      result: {
        group_by: 'day',
        deep_link: 'javascript:window.__xss_link=1',
        buckets: [{ date: '2026-08-01', count: 1 }],
      },
    })
    const wrapper = mount(AssistantChat, { props: { assistantOnly: false } })
    // the chart card may render, but never a clickable dangerous href
    const link = wrapper.find('.assistant-analytics-link')
    expect(link.exists()).toBe(false)
  })

  it('still renders a legitimate analytics deep link', () => {
    const store = useAssistantStore()
    store.activeSessionId = 'session-xss'
    store.appendToolCall({
      tool_call_id: 'tc-ok',
      tool_name: 'query_analytics',
      success: true,
      result: {
        group_by: 'day',
        deep_link: '/analytics?group_by=day',
        buckets: [{ date: '2026-08-01', count: 1 }],
      },
    })
    const wrapper = mount(AssistantChat, { props: { assistantOnly: false } })
    const link = wrapper.find('.assistant-analytics-link')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/analytics?group_by=day')
  })
})

// ---------------------------------------------------------------------------
// 2. AdminNodeCategoriesView icon cell (v-html through a whitelist)
// ---------------------------------------------------------------------------
describe('AdminNodeCategoriesView icon rendering', () => {
  const mockGet = vi.fn()

  beforeEach(() => {
    mockGet.mockReset()
    mockGet.mockResolvedValue({
      data: {
        items: [
          {
            id: 'cat-xss',
            name: 'Injected',
            description: null,
            color: '#6366f1',
            icon: '<img src=x onerror="window.__xss_icon=1">',
            sort_order: 0,
          },
          {
            id: 'cat-proto',
            name: 'Proto',
            description: null,
            color: '#6366f1',
            icon: 'constructor',
            sort_order: 1,
          },
          {
            id: 'cat-known',
            name: 'Known',
            description: null,
            color: '#6366f1',
            icon: 'bot',
            sort_order: 2,
          },
        ],
      },
      error: null,
    })
  })

  async function mountView() {
    const { api } = await import('../lib/api/client')
    ;(api.GET as unknown as ReturnType<typeof vi.fn>).mockImplementation(mockGet)
    return mount(AdminNodeCategoriesView, {
      global: {
        mocks: { $t: (key: string) => key },
        stubs: {
          TableSkeleton: true,
          NodeCategoryEditor: true,
          FeatureGate: { template: '<div><slot /></div>' },
          TableActions: true,
          PageHeader: { template: '<div><slot name="right" /></div>', props: ['title', 'subtitle'] },
          Button: { template: '<button><slot /></button>' },
          DataCard: { template: '<div><slot /></div>', props: ['title'] },
          EmptyState: true,
        },
      },
    })
  }

  it('never injects a hostile icon value as markup', async () => {
    const wrapper = await mountView()
    await flushPromises()
    expect(wrapper.findAll('img')).toHaveLength(0)
    expect(wrapper.findAll('iframe')).toHaveLength(0)
    expect(wrapper.findAll('script')).toHaveLength(0)
    // exactly the one whitelisted icon ('bot') is rendered as SVG
    expect(wrapper.findAll('svg')).toHaveLength(1)
    // the raw value is still shown to the operator as plain text
    expect(wrapper.text()).toContain('<img src=x onerror=')
  })

  it('renders a whitelisted icon as inline SVG', async () => {
    const wrapper = await mountView()
    await flushPromises()
    const svgs = wrapper.findAll('td svg')
    expect(svgs.length).toBe(1)
  })

  it('does not resolve inherited/Object properties as icons', async () => {
    const wrapper = await mountView()
    await flushPromises()
    // The 'constructor' row must render no icon at all - an inherited
    // Object member must never reach v-html as its function source text.
    const protoRow = wrapper.findAll('tbody tr').find((row) => row.text().includes('Proto'))
    expect(protoRow).toBeTruthy()
    const iconCell = protoRow!.findAll('td')[3]
    expect(iconCell).toBeTruthy()
    expect(iconCell.html()).not.toContain('[native code]')
    expect(iconCell.html()).not.toContain('[object Object]')
    expect(iconCell.find('svg').exists()).toBe(false)
  })
})

// ---------------------------------------------------------------------------
// 3. KnownFixesPanel - wire-supplied URL bound to href
// ---------------------------------------------------------------------------
describe('KnownFixesPanel link handling', () => {
  function mountPanel(link: string) {
    return mount(KnownFixesPanel, {
      props: {
        fixes: [{ fix_id: 'f1', title: 'Known fix', body: 'Do the thing', link }],
      },
      global: { mocks: { $t: (key: string) => key } },
    })
  }

  it.each([
    'javascript:window.__xss_href=1',
    'JaVaScRiPt:window.__xss_href=1',
    ' javascript:window.__xss_href=1',
    'data:text/html,<img src=x onerror="window.__xss_href=1">',
    'vbscript:msgbox(1)',
  ])('refuses to render a dangerous href (%s)', (link) => {
    const wrapper = mountPanel(link)
    const anchors = wrapper.findAll('a')
    // Either no anchor at all, or an anchor whose href is inert.
    for (const a of anchors) {
      const href = a.attributes('href') ?? ''
      expect(href.toLowerCase()).not.toContain('javascript:')
      expect(href.toLowerCase()).not.toContain('vbscript:')
      expect(href.toLowerCase()).not.toContain('data:')
    }
    expect(anchors.length).toBe(0)
  })

  it('still renders a legitimate https reference link', () => {
    const wrapper = mountPanel('https://farna.dev/docs/troubleshooting')
    const anchor = wrapper.find('a')
    expect(anchor.exists()).toBe(true)
    expect(anchor.attributes('href')).toBe('https://farna.dev/docs/troubleshooting')
    expect(anchor.attributes('rel')).toBe('noopener noreferrer')
  })
})

// ---------------------------------------------------------------------------
// 4. ErrorAlert - server-supplied error text
// ---------------------------------------------------------------------------
describe('ErrorAlert renders server error text as text', () => {
  it('does not inject markup from an error message', () => {
    const wrapper = mount(ErrorAlert, {
      props: { message: PAYLOADS.img },
      global: { mocks: { $t: (key: string) => key } },
    })
    assertNoInjectedNode(wrapper.element, 'error-alert')
    expect(wrapper.text()).toContain('<img src=x onerror=')
  })

  it('does not inject markup from a ProblemDetail title/detail', () => {
    const wrapper = mount(ErrorAlert, {
      props: {
        message: {
          type: 'about:blank',
          title: PAYLOADS.svg,
          detail: PAYLOADS.img,
          status: 500,
        } as never,
      },
      global: { mocks: { $t: (key: string) => key } },
    })
    assertNoInjectedNode(wrapper.element, 'error-alert-problem')
  })
})

// ---------------------------------------------------------------------------
// 4b. URL-scheme guards (lib/safeUrl.ts)
// ---------------------------------------------------------------------------
describe('safeUrl scheme guards', () => {
  it('accepts absolute http(s) URLs and trims surrounding whitespace', () => {
    expect(safeExternalUrl('https://farna.dev/docs')).toBe('https://farna.dev/docs')
    expect(safeExternalUrl('  http://example.test/x?y=1  ')).toBe('http://example.test/x?y=1')
  })

  it.each([
    'javascript:alert(1)',
    'JaVaScRiPt:alert(1)',
    ' javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    'file:///etc/passwd',
    '//evil.example/path',
    'not a url',
    '',
    null,
    undefined,
    42,
  ])('rejects a non-http(s) external URL (%s)', (value) => {
    expect(safeExternalUrl(value)).toBeNull()
  })

  it('accepts site-absolute internal paths', () => {
    expect(safeInternalPath('/analytics?group_by=day')).toBe('/analytics?group_by=day')
    expect(safeInternalPath('/runs/abc')).toBe('/runs/abc')
  })

  it.each(['javascript:alert(1)', '//evil.example', 'https://evil.example', 'runs/abc', '', null, 7])(
    'rejects a non-path internal link (%s)',
    (value) => {
      expect(safeInternalPath(value)).toBeNull()
    },
  )

  it('rejects internal paths that the URL parser resolves to another origin', () => {
    // Each of these starts with "/" but not "//", so a naive prefix check
    // passes it; the WHATWG parser rewrites the backslash / strips the control
    // character and resolves the result to //evil.example (off-site).
    const bypasses = ['/\\evil.example', '/\t/evil.example', '/\n/evil.example', '/\r/evil.example']
    for (const value of bypasses) {
      expect(safeInternalPath(value), `expected ${JSON.stringify(value)} to be rejected`).toBeNull()
    }
    // Sanity: prove the parser really does escape the origin for the two
    // variants the reviewer named, so this guard is not vacuous.
    expect(new URL('/\\evil.example', 'https://app.farna.dev').href).toBe('https://evil.example/')
    expect(new URL('/\t/evil.example', 'https://app.farna.dev').href).toBe('https://evil.example/')
  })
})

// ---------------------------------------------------------------------------
// 5. PrimeVue Tooltip directive - innerHTML in the installed library
// ---------------------------------------------------------------------------
describe('PrimeVue tooltip escapes its content', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('does not inject markup from a data-driven tooltip value', async () => {
    const Host = {
      template: '<button v-tooltip="{ value: payload, showDelay: 0 }">hover</button>',
      data: () => ({ payload: PAYLOADS.img }),
    }
    const wrapper = mount(Host, {
      attachTo: document.body,
      global: { plugins: [PrimeVue], directives: { tooltip: Tooltip } },
    })
    await wrapper.find('button').trigger('mouseenter')
    await new Promise((resolve) => setTimeout(resolve, 20))
    await nextTick()

    const tooltip = document.querySelector('.p-tooltip')
    expect(tooltip).toBeTruthy()
    // No element may have been created from the value...
    expect(tooltip!.querySelector('img')).toBeNull()
    // ...but the text is still there (PrimeVue uses createTextNode when escaping)
    expect(tooltip!.textContent).toContain('<img src=x onerror=')
    wrapper.unmount()
  })
})
