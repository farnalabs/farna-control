/**
 * The canonical public pricing page.
 *
 * FAR-3324: every upgrade / "View Plans" affordance points here rather than at
 * the in-app `/settings/license` route, which is itself entitlement- and
 * permission-gated — an administrator without it was sent to a page they could
 * not open (in a new tab). One constant so the four surfaces that link to it
 * (FeatureGate, PageTabs, LicenceRenewalNotice, SettingsLicenseView) cannot
 * drift apart.
 */
export const PRICING_URL = 'https://farna.dev/control/pricing/'
