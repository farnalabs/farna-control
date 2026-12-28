import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { createPinia, setActivePinia } from "pinia";

const apiGet = vi.hoisted(() => vi.fn());

const mockManifest = vi.hoisted(() => ({
  sidebar_groups: {
    main: { label: "MAIN", order: 1, default_expanded: true },
  },
  routes: {
    "/": {
      name: "dashboard",
      breadcrumb: "Dashboard",
      sidebar_pinned: true,
      sidebar_order: 0,
      type: "page",
    },
    "/on-flag": {
      name: "on-flag",
      breadcrumb: "On Feature",
      sidebar_group: "main",
      sidebar_order: 1,
      type: "list_page",
      feature_flag: "flag_on",
    },
    "/available-flag": {
      name: "available-flag",
      breadcrumb: "Available Feature",
      sidebar_group: "main",
      sidebar_order: 2,
      type: "list_page",
      feature_flag: "flag_available",
    },
    "/off-flag": {
      name: "off-flag",
      breadcrumb: "Off Feature",
      sidebar_group: "main",
      sidebar_order: 3,
      type: "list_page",
      feature_flag: "flag_off",
    },
    "/instance-off": {
      name: "instance-off",
      breadcrumb: "Instance Off Feature",
      sidebar_group: "main",
      sidebar_order: 4,
      type: "list_page",
      feature_flag: "flag_instance",
    },
    "/licensed": {
      name: "licensed",
      breadcrumb: "Licensed Feature",
      sidebar_group: "main",
      sidebar_order: 5,
      type: "list_page",
      feature_flag: "flag_licensed",
    },
    "/nested": {
      name: "nested",
      breadcrumb: "Nested Feature",
      sidebar_group: "main",
      sidebar_order: 6,
      type: "list_page",
      feature_flag: "flag_nested",
    },
    "/nested/:id": {
      name: "nested-detail",
      breadcrumb: "Nested Detail",
      parent: "/nested",
      sidebar_group: null,
      sidebar_order: null,
      type: "detail_page",
    },
    "/plain": {
      name: "plain",
      breadcrumb: "Plain Page",
      sidebar_group: "main",
      sidebar_order: 7,
      type: "list_page",
    },
    "/empty-flag": {
      name: "empty-flag",
      breadcrumb: "Empty Flag",
      sidebar_group: null,
      sidebar_order: null,
      type: "form_page",
      feature_flag: "",
    },
    "/broken": null,
  },
}));

const planPayload = {
  license: { tier: "community", expires_at: null, org_id: null },
  dev_mode: false,
  entitlements: [
    { key: "sso", name: "SSO", description: "SSO", granted: false, flags: ["flag_licensed"] },
  ],
  flags: [
    {
      name: "flag_on",
      description: "On",
      tier: "community",
      currently_active: true,
      source: "default",
      organisation_position: "on",
    },
    {
      name: "flag_available",
      description: "Available",
      tier: "community",
      currently_active: true,
      source: "default",
      organisation_position: "available",
    },
    {
      name: "flag_off",
      description: "Off",
      tier: "community",
      currently_active: false,
      source: "organisation",
      organisation_position: "off",
    },
    {
      name: "flag_instance",
      description: "Instance off",
      tier: "community",
      currently_active: false,
      source: "instance",
      organisation_position: "on",
    },
    {
      name: "flag_licensed",
      description: "Not licensed",
      tier: "team",
      currently_active: false,
      source: "default",
      organisation_position: "on",
    },
    {
      name: "flag_nested",
      description: "Nested",
      tier: "community",
      currently_active: true,
      source: "default",
      organisation_position: "on",
    },
  ],
};

const tiersPayload = {
  tiers: [{ tier_id: "community", label: "Community", rank: 0 }],
};

vi.mock("@/manifest.yaml", () => ({ default: mockManifest }));

vi.mock("../lib/api/client", () => ({
  api: { GET: apiGet, PUT: vi.fn(), DELETE: vi.fn(), POST: vi.fn(), PATCH: vi.fn() },
  getAccessToken: vi.fn(() => null),
  isDemoSession: vi.fn(() => false),
}));

import {
  getVisibleNavGroups,
  isNavItemVisible,
  resolveRouteFeatureFlag,
  type NavItem,
  type NavVisibilityContext,
} from "../config/navigation";
import { useNavVisibilityContext } from "../composables/useNavVisibilityContext";
import { usePlanStore } from "../stores/planStore";
import { useFeatureVisibilityStore } from "../stores/featureVisibility";

interface SetupOptions {
  preferences?: Record<string, string>;
}

async function setup(options: SetupOptions = {}) {
  apiGet.mockImplementation((path: string) => {
    if (path === "/api/v1/plan") return Promise.resolve({ data: planPayload, error: undefined });
    if (path === "/api/v1/admin/tiers") {
      return Promise.resolve({ data: tiersPayload, error: undefined });
    }
    if (path === "/api/v1/auth/permissions") {
      return Promise.resolve({ data: { permissions: [] }, error: undefined });
    }
    if (path === "/api/v1/me/feature-visibility") {
      return Promise.resolve({
        data: { preferences: options.preferences ?? {} },
        error: undefined,
      });
    }
    return Promise.resolve({ data: null, error: undefined });
  });
  const pinia = createPinia();
  setActivePinia(pinia);
  const planStore = usePlanStore();
  await planStore.fetchPlan();
  const visibilityStore = useFeatureVisibilityStore();
  await visibilityStore.fetchPreferences();
  const ctx = useNavVisibilityContext();
  return { planStore, visibilityStore, ctx };
}

function visiblePaths(ctx: NavVisibilityContext): string[] {
  return getVisibleNavGroups(ctx).flatMap((group) => group.items.map((item) => item.to));
}

describe("personal feature visibility in the sidebar (FAR-3450)", () => {
  beforeEach(() => {
    apiGet.mockReset();
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("derives allowed state and organisation position like the admin Features page", async () => {
    const { planStore } = await setup();

    expect(planStore.organisationPositions).toEqual({
      flag_on: "on",
      flag_available: "available",
      flag_off: "off",
      flag_instance: "on",
      flag_licensed: "on",
      flag_nested: "on",
    });
    expect(planStore.featureState("flag_on")).toBe("on");
    expect(planStore.featureState("flag_available")).toBe("available");
    expect(planStore.featureState("flag_off")).toBe("off");
    expect(planStore.featureState("flag_instance")).toBe("not_available");
    expect(planStore.featureState("flag_licensed")).toBe("not_licensed");
    expect(planStore.featureState("unknown_flag")).toBe("off");
  });

  it("defaults to the organisation position: On is shown, Available and disallowed are hidden", async () => {
    setActivePinia(createPinia());
    const { ctx } = await setup();

    const paths = visiblePaths(ctx.value);

    expect(paths).toContain("/on-flag");
    expect(paths).toContain("/plain");
    // Available is allowed, but not in the sidebar by default.
    expect(paths).not.toContain("/available-flag");
    expect(paths).not.toContain("/off-flag");
    expect(paths).not.toContain("/instance-off");
    expect(paths).not.toContain("/licensed");
  });

  it("hides an On feature the person chose to hide", async () => {
    setActivePinia(createPinia());
    const { ctx } = await setup({ preferences: { flag_on: "hide" } });

    const paths = visiblePaths(ctx.value);

    expect(paths).not.toContain("/on-flag");
    expect(paths).toContain("/plain");
  });

  it("shows an Available feature when the person chose to show it", async () => {
    setActivePinia(createPinia());
    const { ctx } = await setup({ preferences: { flag_available: "show" } });

    const paths = visiblePaths(ctx.value);

    expect(paths).toContain("/available-flag");
  });

  it("never lets a show preference reveal a disallowed feature", async () => {
    setActivePinia(createPinia());
    const { ctx } = await setup({
      preferences: { flag_off: "show", flag_instance: "show", flag_licensed: "show" },
    });

    const paths = visiblePaths(ctx.value);

    expect(paths).not.toContain("/off-flag");
    expect(paths).not.toContain("/instance-off");
    expect(paths).not.toContain("/licensed");
  });

  it("treats a failed preference read as inherit (fail open), not as hide", async () => {
    setActivePinia(createPinia());
    apiGet.mockImplementation((path: string) => {
      if (path === "/api/v1/plan") return Promise.resolve({ data: planPayload, error: undefined });
      if (path === "/api/v1/admin/tiers") {
        return Promise.resolve({ data: tiersPayload, error: undefined });
      }
      if (path === "/api/v1/auth/permissions") {
        return Promise.resolve({ data: { permissions: [] }, error: undefined });
      }
      if (path === "/api/v1/me/feature-visibility") {
        return Promise.resolve({ data: undefined, error: { detail: "unavailable" } });
      }
      return Promise.resolve({ data: null, error: undefined });
    });
    const planStore = usePlanStore();
    await planStore.fetchPlan();
    const visibilityStore = useFeatureVisibilityStore();
    await visibilityStore.fetchPreferences();
    const ctx = useNavVisibilityContext();

    expect(visibilityStore.source).toBe("unavailable");
    expect(visiblePaths(ctx.value)).toContain("/on-flag");
  });

  it("falls back to the allowed-only rule when a context omits the personal predicate", () => {
    const item: NavItem = {
      to: "/on-flag",
      icon: "File",
      label: "On Feature",
      labelKey: "nav.on-flag",
      requiredFeatureFlag: "flag_on",
    };
    const ctx: NavVisibilityContext = {
      isSystemAdmin: false,
      userRole: "viewer",
      userPermissions: [],
      devMode: false,
      tierInfoLoaded: true,
      planLoaded: true,
      isEntitlementGranted: () => true,
      isDemoSession: false,
      isFeatureEnabled: () => true,
    };

    expect(isNavItemVisible(item, ctx)).toBe(true);
  });
});

describe("resolveRouteFeatureFlag", () => {
  it("resolves a top-level manifest feature flag", () => {
    expect(resolveRouteFeatureFlag({ path: "/on-flag", name: "on-flag", matched: [] })).toBe(
      "flag_on",
    );
  });

  it("inherits the owning ancestor's flag for nested detail routes", () => {
    expect(
      resolveRouteFeatureFlag({
        path: "/nested/123",
        name: "nested-detail",
        matched: [
          { name: "nested", path: "/nested" },
          { name: "nested-detail", path: "/nested/:id" },
        ],
      }),
    ).toBe("flag_nested");
  });

  it("returns null for a route with no flag", () => {
    expect(resolveRouteFeatureFlag({ path: "/plain", name: "plain", matched: [] })).toBeNull();
  });

  it("treats an empty manifest flag as no flag", () => {
    expect(
      resolveRouteFeatureFlag({ path: "/empty-flag", name: "empty-flag", matched: [] }),
    ).toBeNull();
  });

  it("falls back to the hydrated route meta when the route is not in the manifest", () => {
    expect(
      resolveRouteFeatureFlag({
        path: "/outside-manifest",
        name: null,
        matched: [],
        meta: { featureFlag: "meta_flag" },
      }),
    ).toBe("meta_flag");
  });

  it("returns null for an unplaceable route with no meta flag", () => {
    expect(resolveRouteFeatureFlag({ path: "/outside-manifest", name: null, matched: [] })).toBeNull();
    expect(
      resolveRouteFeatureFlag({
        path: "/outside-manifest",
        name: null,
        matched: [],
        meta: { featureFlag: "" },
      }),
    ).toBeNull();
  });

  it("stops on a malformed manifest entry", () => {
    expect(resolveRouteFeatureFlag({ path: "/broken", name: null, matched: [] })).toBeNull();
  });
});
