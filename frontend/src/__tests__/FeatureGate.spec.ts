import { describe, it, expect, beforeEach, vi } from 'vitest'
import { defineComponent } from 'vue'
import { mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { usePlanStore, type PlanEntitlement } from '../stores/planStore'
import FeatureGate from '../components/FeatureGate.vue'

/**
 * FAR-2665: the lock copy is decided by the ENTITLEMENT registry in the plan
 * payload, not by a static per-view tier prop. A flag mapped to an ungranted
 * entitlement is a commercial capability (upgrade wording + View Plans); a flag
 * no entitlement covers is behaviour the org switched off (no upgrade can help).
 */
function entitlements(overrides: Partial<PlanEntitlement>[] = []): PlanEntitlement[] {
  const base: PlanEntitlement[] = [
    { key: 'identity', name: 'Identity', description: '', granted: false, flags: ['sso', 'scim', 'team_rbac'] },
    { key: 'audit_evidence', name: 'Audit and evidence', description: '', granted: false, flags: ['audit_viewer', 'admin_run_retention'] },
    { key: 'cost_governance', name: 'Cost governance', description: '', granted: false, flags: ['admin_spend_limits', 'admin_cost_controls', 'admin_cost_breakdown'] },
  ]
  return base.map((entry) => ({ ...entry, ...(overrides.find((o) => o.key === entry.key) ?? {}) }))
}

describe('FeatureGate', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('shows content when feature is enabled', () => {
    const store = usePlanStore()
    store.$patch({ features: { 'test-feature': true } })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'test-feature' },
      slots: { default: 'Gated Content' },
    })

    expect(wrapper.text()).toContain('Gated Content')
    expect(wrapper.find('[data-testid^="feature-gate-lock-"]').exists()).toBe(false)
  })

  it('shows the generic administrator copy when a flag no entitlement covers is disabled', () => {
    // FAR-3298: an off flag with NO org override recorded cannot be attributed
    // to the instance or the organisation — the SPA holds no per-flag source,
    // so this covers the instance kill switch, a default-OFF flag AND an org
    // disable for a caller who never loaded overrides. The copy therefore asks
    // an ADMINISTRATOR generically and offers no purchase link, rather than
    // sending the caller to a system administrator who may be unable to help.
    const store = usePlanStore()
    store.$patch({ features: { mcp_server: false }, entitlements: entitlements() })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'mcp_server' },
      slots: { default: 'Gated Content' },
    })

    const lock = wrapper.find('[data-testid^="feature-gate-lock-"]')
    expect(lock.exists()).toBe(true)
    expect(lock.text()).toContain('Feature not available')
    expect(lock.text()).not.toContain('Team Feature')
    expect(lock.text()).not.toContain('Available on higher plan tier')
    expect(lock.text()).toContain('Ask an administrator')
    expect(lock.text()).not.toContain('Only a system administrator')
  })

  it('names the organisation when an explicit org override disabled the flag', () => {
    // FAR-3298: the org override is the only org-level disable path the SPA can
    // see, so it is the only thing attributed to the organisation.
    const store = usePlanStore()
    store.$patch({
      features: { mcp_server: true },
      orgOverrides: { mcp_server: false },
      entitlements: entitlements(),
    })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'mcp_server' },
      slots: { default: 'Gated Content' },
    })

    const lock = wrapper.find('[data-testid^="feature-gate-lock-"]')
    expect(lock.text()).toContain('Disabled for your organization')
    expect(lock.text()).toContain('turned off for your organization')
    expect(lock.text()).not.toContain('Only a system administrator')
    expect(lock.find('a').exists()).toBe(false)
  })

  it('offers a retry, not a redirect, when the plan never resolved (FAR-3298)', async () => {
    // The state the ticket exists for: a plan read that settled without a
    // payload used to be indistinguishable from a disabled feature, so the gate
    // claimed the org had switched it off. It must now say it does not know and
    // offer a retry.
    const store = usePlanStore()
    store.$patch({ features: {}, flagsSource: 'unavailable', entitlements: [] })
    const fetchPlan = vi.spyOn(store, 'fetchPlan').mockResolvedValue(undefined)

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'observability' },
      slots: { default: 'Gated Content' },
    })

    const lock = wrapper.find('[data-testid^="feature-gate-lock-"]')
    expect(lock.exists()).toBe(true)
    expect(lock.text()).toContain('Feature availability unknown')
    expect(lock.text()).toContain('could not be loaded')
    // Never the disabled copy: nothing is known about the flag yet.
    expect(lock.text()).not.toContain('turned off')
    expect(lock.find('a').exists()).toBe(false)

    await wrapper.find('[data-testid^="feature-gate-retry-"]').trigger('click')
    expect(fetchPlan).toHaveBeenCalledTimes(1)
  })

  it('omits the pricing link for a behaviour-only gate', () => {
    const store = usePlanStore()
    store.$patch({ features: { mcp_server: false }, entitlements: entitlements() })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'mcp_server' },
      slots: { default: 'Gated Content' },
    })

    expect(wrapper.find('[data-testid^="feature-gate-lock-"] a').exists()).toBe(false)
  })

  it('renders the commercial copy and entitlement label for an ungranted capability', () => {
    const store = usePlanStore()
    store.$patch({ features: { audit_viewer: false }, entitlements: entitlements() })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'audit_viewer' },
      slots: { default: 'Gated Content' },
    })

    const lock = wrapper.find('[data-testid^="feature-gate-lock-"]')
    expect(lock.text()).toContain('Team Feature')
    // FAR-3298: the CTA and the tooltip name the PUBLIC pricing page — the
    // old in-app /settings/license target bounced administrators who could not
    // open it.
    expect(lock.find('[data-testid="lock-icon"]').attributes('title')).toBe(
      'Available on higher plan tier — Audit and evidence',
    )
    // The public pricing URL still drives the CTA href, but it is no longer
    // interpolated into visible body copy or the tooltip (FAR-3298 review).
    expect(lock.find('a').attributes('href')).toBe('https://farna.dev/control/pricing/')
    expect(lock.find('a').exists()).toBe(true)
  })

  it('shows the generic administrator copy when the entitlement is granted but the flag is switched off', () => {
    // FAR-1283 + FAR-2665: an operator kill switch (feature_flag_catalog
    // is_active=false) turns the flag off while the licence still GRANTS the
    // entitlement. No purchase can re-enable it, so the gate must not claim
    // "Team Feature" / "Available on higher plan tier" or offer View Plans.
    const store = usePlanStore()
    store.$patch({
      features: { team_rbac: false },
      entitlements: entitlements([{ key: 'identity', granted: true }]),
    })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'team_rbac' },
      slots: { default: 'Gated Content' },
    })

    const lock = wrapper.find('[data-testid^="feature-gate-lock-"]')
    expect(lock.exists()).toBe(true)
    expect(lock.text()).toContain('Feature not available')
    expect(lock.text()).toContain('Ask an administrator')
    expect(lock.text()).not.toContain('Team Feature')
    expect(lock.text()).not.toContain('Available on higher plan tier')
    expect(lock.find('a').exists()).toBe(false)
  })

  it('locks directly on a requiredEntitlement (no per-capability flag)', () => {
    const store = usePlanStore()
    store.$patch({
      features: {},
      entitlements: entitlements([{ key: 'cost_governance', granted: true }]),
    })

    const lockedWrapper = mount(FeatureGate, {
      props: { requiredEntitlement: 'identity' },
      slots: { default: 'Gated Content' },
    })
    expect(lockedWrapper.find('[data-testid^="feature-gate-lock-"]').exists()).toBe(true)

    const openWrapper = mount(FeatureGate, {
      props: { requiredEntitlement: 'cost_governance' },
      slots: { default: 'Gated Content' },
    })
    expect(openWrapper.text()).toContain('Gated Content')
  })

  it('renders locked slot when feature is disabled', () => {
    const store = usePlanStore()
    store.$patch({ features: { 'test-feature': false }, entitlements: entitlements() })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'test-feature' },
      slots: {
        default: 'Gated Content',
        locked: '<span data-testid="custom-locked">Upgrade required</span>',
      },
    })

    expect(wrapper.find('[data-testid="custom-locked"]').exists()).toBe(true)
  })

  it('does not render locked slot when feature is enabled', () => {
    const store = usePlanStore()
    store.$patch({ features: { 'test-feature': true } })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'test-feature' },
      slots: {
        default: 'Gated Content',
        locked: '<span data-testid="custom-locked">Upgrade required</span>',
      },
    })

    expect(wrapper.find('[data-testid="custom-locked"]').exists()).toBe(false)
  })

  it('keeps the behaviour copy when the entitlement registry has not loaded', () => {
    // No entitlement payload yet: the gate must not claim a purchase would fix
    // a flag it cannot classify.
    const store = usePlanStore()
    store.$patch({ features: { audit_viewer: false }, entitlements: [] })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'audit_viewer' },
      slots: { default: 'Gated Content' },
    })

    const lock = wrapper.find('[data-testid^="feature-gate-lock-"]')
    expect(lock.text()).toContain('Feature not available')
    expect(lock.find('a').exists()).toBe(false)
  })

  it('applies the generic administrator copy in the show-disabled banner too', () => {
    const store = usePlanStore()
    store.$patch({ features: { mcp_server: false }, entitlements: entitlements() })

    const wrapper = mount(FeatureGate, {
      props: { featureName: 'mcp_server', showDisabled: true },
      slots: { default: 'Gated Content' },
    })

    const banner = wrapper.find('[data-testid^="feature-gate-disabled-"]')
    expect(banner.find('[data-testid^="feature-gate-title-"]').text()).toBe('Feature not available')
    expect(banner.text()).not.toContain('Team Feature')
    expect(banner.find('a').exists()).toBe(false)
  })

  it('gives two gates on one page distinct disabled/lock/title ids (FAR-2719)', () => {
    // A page can render several gates (e.g. /governance). FAR-2714 made the
    // gate root per-instance; FAR-2719 does the same for the disabled/lock/
    // title markers, otherwise two gates collide and Playwright strict-mode
    // getByTestId matches more than one element. Both gates mount inside ONE
    // app (useId's counter is per-app, so two separate mounts would both
    // allocate the same suffix and mask the collision).
    const store = usePlanStore()
    store.$patch({ features: { mcp_server: false }, entitlements: entitlements() })

    const Host = defineComponent({
      components: { FeatureGate },
      template: `
        <div>
          <FeatureGate feature-name="mcp_server" :show-disabled="true" />
          <FeatureGate required-entitlement="identity" />
        </div>`,
    })

    const wrapper = mount(Host)
    const ids = wrapper.findAll('[data-testid]').map((el) => el.attributes('data-testid') ?? '')
    const gateIds = ids.filter((id) => id.startsWith('feature-gate-'))

    // One disabled banner + one lock screen renders two gate titles; every
    // gate id across both must be unique.
    expect(new Set(gateIds).size).toBe(gateIds.length)

    // Each marker carries its per-instance suffix — reverting any of the three
    // to a static id drops it from its suffixed family and fails here too.
    expect(gateIds.filter((id) => id.startsWith('feature-gate-disabled-'))).toHaveLength(1)
    expect(gateIds.filter((id) => id.startsWith('feature-gate-lock-'))).toHaveLength(1)
    expect(gateIds.filter((id) => id.startsWith('feature-gate-title-'))).toHaveLength(2)
  })
})
