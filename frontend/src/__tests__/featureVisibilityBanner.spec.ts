import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { mount, flushPromises } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { nextTick } from "vue";
import { useRoute, useRouter } from "vue-router";

const apiGet = vi.hoisted(() => vi.fn());
const apiPut = vi.hoisted(() => vi.fn());

vi.mock("../lib/api/client", () => ({
  api: {
    GET: apiGet,
    PUT: apiPut,
    POST: vi.fn(),
    PATCH: vi.fn(),
    DELETE: vi.fn(),
  },
  getAccessToken: vi.fn(() => "mock-token"),
  clearAccessTokenForLogout: vi.fn(),
  isDemoSession: vi.fn(() => false),
  setAccessToken: vi.fn(),
  clearAccessToken: vi.fn(),
  onAuthChange: vi.fn(() => vi.fn()),
}));

const planPayload = {
  license: { tier: "community", expires_at: null, org_id: null },
  dev_mode: false,
  entitlements: [],
  flags: [
    {
      name: "webhook_notification_log",
      description: "Webhook notification delivery log",
      tier: "community",
      currently_active: true,
      source: "default",
      organisation_position: "on",
    },
  ],
};

import AppLayout from "../components/AppLayout.vue";
import { useFeatureVisibilityStore } from "../stores/featureVisibility";

interface RouteSetup {
  path?: string;
  name?: string | null;
  meta?: Record<string, unknown>;
  matched?: Array<{ name?: string; path: string }>;
}

function setRoute(setup: RouteSetup = {}): void {
  const route = useRoute() as unknown as Record<string, unknown>;
  route.path = setup.path ?? "/admin/notification-delivery";
  route.fullPath = setup.path ?? "/admin/notification-delivery";
  route.name = setup.name === undefined ? "admin-notification-delivery" : setup.name;
  route.meta = setup.meta ?? {};
  route.matched = setup.matched ?? [];
}

interface MountOptions extends RouteSetup {
  preferences?: Record<string, string>;
}

async function mountLayout(options: MountOptions = {}) {
  setRoute(options);
  apiGet.mockImplementation((path: string) => {
    if (path === "/api/v1/me/feature-visibility") {
      return Promise.resolve({
        data: { preferences: options.preferences ?? {} },
        error: undefined,
      });
    }
    if (path === "/api/v1/plan") {
      return Promise.resolve({ data: planPayload, error: undefined });
    }
    if (path === "/api/v1/admin/tiers") {
      return Promise.resolve({
        data: { tiers: [{ tier_id: "community", label: "Community", rank: 0 }] },
        error: undefined,
      });
    }
    if (path === "/api/v1/auth/permissions") {
      return Promise.resolve({ data: { permissions: [] }, error: undefined });
    }
    return Promise.resolve({ data: null, error: undefined });
  });
  const pinia = createPinia();
  setActivePinia(pinia);
  const wrapper = mount(AppLayout, {
    global: {
      plugins: [pinia],
      stubs: {
        LogoMark: true,
        "router-view": { template: '<div data-testid="page-content">Page content</div>' },
      },
    },
  });
  for (let i = 0; i < 6; i += 1) await flushPromises();
  await nextTick();
  return { wrapper };
}

describe("hidden-from-sidebar banner (FAR-3450 state D)", () => {
  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset();
    apiPut.mockReset();
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders the line and Show it button above the page content when the route's feature is hidden", async () => {
    const { wrapper } = await mountLayout({ preferences: { webhook_notification_log: "hide" } });

    const banner = wrapper.find('[data-testid="hidden-from-sidebar-banner"]');
    expect(banner.exists()).toBe(true);
    expect(banner.text()).toContain("Hidden from your sidebar.");
    expect(wrapper.find('[data-testid="hidden-from-sidebar-show"]').text()).toBe("Show it");
    // The page itself still renders normally.
    expect(wrapper.find('[data-testid="page-content"]').exists()).toBe(true);
  });

  it("writes the show preference without navigating and removes the banner", async () => {
    apiPut.mockResolvedValue({
      data: { preferences: { webhook_notification_log: "show" } },
      error: undefined,
    });
    const { wrapper } = await mountLayout({ preferences: { webhook_notification_log: "hide" } });
    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>;

    expect(wrapper.find('[data-testid="hidden-from-sidebar-banner"]').exists()).toBe(true);
    await wrapper.find('[data-testid="hidden-from-sidebar-show"]').trigger("click");
    for (let i = 0; i < 4; i += 1) await flushPromises();
    await nextTick();

    expect(apiPut).toHaveBeenCalledWith("/api/v1/me/feature-visibility/{flag_name}", {
      params: { path: { flag_name: "webhook_notification_log" } },
      body: { value: "show" },
    });
    expect(useFeatureVisibilityStore().preferenceFor("webhook_notification_log")).toBe("show");
    expect(wrapper.find('[data-testid="hidden-from-sidebar-banner"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="page-content"]').exists()).toBe(true);
    expect(push).not.toHaveBeenCalled();
  });

  it("surfaces a failure and keeps the banner when the show write fails", async () => {
    apiPut.mockResolvedValue({ data: undefined, error: { detail: "nope" } });
    const { wrapper } = await mountLayout({ preferences: { webhook_notification_log: "hide" } });

    await wrapper.find('[data-testid="hidden-from-sidebar-show"]').trigger("click");
    for (let i = 0; i < 4; i += 1) await flushPromises();
    await nextTick();

    expect(wrapper.find('[data-testid="hidden-from-sidebar-banner"]').exists()).toBe(true);
    const alert = wrapper.find('[role="alert"]');
    expect(alert.exists()).toBe(true);
    expect(alert.text()).toBe("Could not show this feature. Try again.");
    expect(useFeatureVisibilityStore().preferenceFor("webhook_notification_log")).toBe("hide");
  });

  it.each([
    ["no preference", {}],
    ["a show preference", { webhook_notification_log: "show" }],
  ])("does not render the banner with %s", async (_label, preferences) => {
    const { wrapper } = await mountLayout({ preferences });

    expect(wrapper.find('[data-testid="hidden-from-sidebar-banner"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="page-content"]').exists()).toBe(true);
  });

  it("does not render the banner on a route with no feature flag", async () => {
    const { wrapper } = await mountLayout({
      path: "/",
      name: "dashboard",
      preferences: { webhook_notification_log: "hide" },
    });

    expect(wrapper.find('[data-testid="hidden-from-sidebar-banner"]').exists()).toBe(false);
  });

  it("renders the banner on a nested detail route inheriting its flag", async () => {
    // The real manifest has no children under a flagged route, so drive the
    // meta fallback path: an unplaceable route carrying the hydrated flag.
    const { wrapper } = await mountLayout({
      path: "/nested-detail/42",
      name: null,
      meta: { featureFlag: "webhook_notification_log" },
      preferences: { webhook_notification_log: "hide" },
    });

    expect(wrapper.find('[data-testid="hidden-from-sidebar-banner"]').exists()).toBe(true);
  });

  it("ignores a show action when the current route has no feature flag", async () => {
    const { wrapper } = await mountLayout({
      path: "/",
      name: "dashboard",
      preferences: {},
    });
    const vm = wrapper.vm as unknown as { showHiddenFeature?: () => void };

    expect(vm.showHiddenFeature).toBeTypeOf("function");
    vm.showHiddenFeature?.();
    await flushPromises();

    expect(apiPut).not.toHaveBeenCalled();
  });
});
