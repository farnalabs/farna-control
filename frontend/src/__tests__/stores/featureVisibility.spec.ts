import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { setActivePinia, createPinia } from "pinia";

const apiGet = vi.hoisted(() => vi.fn());
const apiPut = vi.hoisted(() => vi.fn());
const getToken = vi.hoisted(() => vi.fn());

vi.mock("../../lib/api/client", () => ({
  api: { GET: apiGet, PUT: apiPut },
  getAccessToken: getToken,
}));

// The REAL auth module: the store subscribes to its listener registry, so the
// principal-switch tests drive the same setAccessToken / clearAccessToken choke
// point the app's login and teardown paths use.
import { clearAccessToken, setAccessToken } from "../../lib/api/auth";
import { useFeatureVisibilityStore } from "../../stores/featureVisibility";

function base64Url(value: object): string {
  return btoa(JSON.stringify(value))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replace(/=+$/, "");
}

function tokenFor(sub: string): string {
  return `${base64Url({ alg: "HS256", typ: "JWT" })}.${base64Url({ sub })}.sig`;
}

describe("useFeatureVisibilityStore", () => {
  beforeEach(() => {
    localStorage.clear();
    getToken.mockImplementation(() => localStorage.getItem("farna_access_token"));
    apiGet.mockReset();
    apiPut.mockReset();
    setActivePinia(createPinia());
    vi.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("starts with an empty map and every flag inheriting", () => {
    const store = useFeatureVisibilityStore();

    expect(store.preferences).toEqual({});
    expect(store.source).toBe("none");
    expect(store.preferenceFor("webhook_notification_log")).toBe("none");
  });

  it("loads the preference map from GET /api/v1/me/feature-visibility", async () => {
    setAccessToken(tokenFor("user-a"));
    apiGet.mockResolvedValue({
      data: {
        preferences: {
          webhook_notification_log: "hide",
          assistant: "show",
          junk: "maybe",
          other: 5,
        },
      },
      error: undefined,
    });
    const store = useFeatureVisibilityStore();

    await store.fetchPreferences();

    expect(apiGet).toHaveBeenCalledWith("/api/v1/me/feature-visibility");
    expect(store.source).toBe("server");
    expect(store.preferences).toEqual({
      webhook_notification_log: "hide",
      assistant: "show",
    });
    expect(store.preferenceFor("webhook_notification_log")).toBe("hide");
    expect(store.preferenceFor("assistant")).toBe("show");
    expect(store.preferenceFor("absent")).toBe("none");
  });

  it("requests the map only once per session and shares an in-flight request", async () => {
    apiGet.mockResolvedValue({ data: { preferences: { assistant: "show" } }, error: undefined });
    const store = useFeatureVisibilityStore();

    const first = store.fetchPreferences();
    const second = store.fetchPreferences();
    await Promise.all([first, second]);
    await store.fetchPreferences();

    expect(apiGet).toHaveBeenCalledTimes(1);
    expect(store.source).toBe("server");
  });

  it.each([
    ["an error result", { data: undefined, error: { detail: "unavailable" } }],
    ["a body without preferences", { data: {}, error: undefined }],
    ["a non-object preferences value", { data: { preferences: "bad" }, error: undefined }],
  ])("fails open when the read settles with %s", async (_label, result) => {
    apiGet.mockResolvedValue(result);
    const store = useFeatureVisibilityStore();

    await store.fetchPreferences();

    expect(store.source).toBe("unavailable");
    expect(store.preferences).toEqual({});
    // Fail open: the personal layer is treated as no preference, never as hide.
    expect(store.preferenceFor("webhook_notification_log")).toBe("none");
    expect(console.warn).toHaveBeenCalled();
  });

  it("fails open when the read rejects", async () => {
    apiGet.mockRejectedValue(new Error("network down"));
    const store = useFeatureVisibilityStore();

    await store.fetchPreferences();

    expect(store.source).toBe("unavailable");
    expect(store.preferences).toEqual({});
  });

  it("refetchPreferences clears unavailable and fetches again", async () => {
    apiGet
      .mockResolvedValueOnce({ data: undefined, error: { detail: "unavailable" } })
      .mockResolvedValueOnce({ data: { preferences: { assistant: "show" } }, error: undefined });
    const store = useFeatureVisibilityStore();

    await store.fetchPreferences();
    expect(store.source).toBe("unavailable");

    await store.refetchPreferences();

    expect(apiGet).toHaveBeenCalledTimes(2);
    expect(store.source).toBe("server");
    expect(store.preferenceFor("assistant")).toBe("show");
  });

  it("writes hide and show through the PUT endpoint and applies the returned map", async () => {
    apiPut
      .mockResolvedValueOnce({
        data: { preferences: { webhook_notification_log: "hide" } },
        error: undefined,
      })
      .mockResolvedValueOnce({
        data: { preferences: { webhook_notification_log: "show" } },
        error: undefined,
      });
    const store = useFeatureVisibilityStore();

    expect(await store.hide("webhook_notification_log")).toBe(true);
    expect(apiPut).toHaveBeenLastCalledWith("/api/v1/me/feature-visibility/{flag_name}", {
      params: { path: { flag_name: "webhook_notification_log" } },
      body: { value: "hide" },
    });
    expect(store.preferenceFor("webhook_notification_log")).toBe("hide");
    expect(store.source).toBe("server");

    expect(await store.show("webhook_notification_log")).toBe(true);
    expect(apiPut).toHaveBeenLastCalledWith("/api/v1/me/feature-visibility/{flag_name}", {
      params: { path: { flag_name: "webhook_notification_log" } },
      body: { value: "show" },
    });
    expect(store.preferenceFor("webhook_notification_log")).toBe("show");
    expect(apiPut).toHaveBeenCalledTimes(2);
  });

  it("clears a preference with inherit via reset", async () => {
    apiPut.mockResolvedValue({ data: { preferences: {} }, error: undefined });
    const store = useFeatureVisibilityStore();

    expect(await store.reset("assistant")).toBe(true);

    expect(apiPut).toHaveBeenCalledWith("/api/v1/me/feature-visibility/{flag_name}", {
      params: { path: { flag_name: "assistant" } },
      body: { value: "inherit" },
    });
    expect(store.preferenceFor("assistant")).toBe("none");
  });

  it.each([
    ["an error result", () => apiPut.mockResolvedValue({ data: undefined, error: { detail: "nope" } })],
    ["a rejected request", () => apiPut.mockRejectedValue(new Error("down"))],
    ["a response with no preferences map", () => apiPut.mockResolvedValue({ data: {}, error: undefined })],
  ])("keeps the previous map when the write returns %s", async (_label, arrange) => {
    arrange();
    const store = useFeatureVisibilityStore();
    store.preferences = { webhook_notification_log: "hide" };

    expect(await store.show("webhook_notification_log")).toBe(false);

    expect(store.preferences).toEqual({ webhook_notification_log: "hide" });
    expect(console.warn).toHaveBeenCalled();
  });

  it("drops the map when the principal changes and keeps it on a same-principal token refresh", async () => {
    setAccessToken(tokenFor("user-a"));
    apiGet.mockResolvedValue({ data: { preferences: { assistant: "hide" } }, error: undefined });
    const store = useFeatureVisibilityStore();
    await store.fetchPreferences();
    expect(store.preferences).toEqual({ assistant: "hide" });

    // A rotated token for the SAME person keeps the resolved map.
    setAccessToken(tokenFor("user-a"));
    expect(store.source).toBe("server");
    expect(store.preferences).toEqual({ assistant: "hide" });

    // Another account signing in on the same SPA drops it and re-reads.
    setAccessToken(tokenFor("user-b"));
    expect(store.preferences).toEqual({});
    expect(store.source).toBe("none");

    apiGet.mockResolvedValue({ data: { preferences: { assistant: "show" } }, error: undefined });
    await store.fetchPreferences();
    expect(store.preferences).toEqual({ assistant: "show" });
    expect(apiGet).toHaveBeenCalledTimes(2);

    // Logout clears it too.
    clearAccessToken();
    expect(store.preferences).toEqual({});
    expect(store.source).toBe("none");
  });

  it("ignores a response that lands after the principal changed", async () => {
    setAccessToken(tokenFor("user-a"));
    let resolveGet: (value: unknown) => void = () => {};
    apiGet.mockReturnValue(
      new Promise((resolve) => {
        resolveGet = resolve;
      }),
    );
    const store = useFeatureVisibilityStore();

    const pending = store.fetchPreferences();
    setAccessToken(tokenFor("user-b"));
    resolveGet({ data: { preferences: { assistant: "hide" } }, error: undefined });
    await pending;

    expect(store.preferences).toEqual({});
    expect(store.source).toBe("none");
  });

  it("drops a write response that lands after the principal changed", async () => {
    setAccessToken(tokenFor("user-a"));
    apiGet.mockResolvedValue({ data: { preferences: {} }, error: undefined });
    let resolvePut: (value: unknown) => void = () => {};
    apiPut.mockReturnValue(
      new Promise((resolve) => {
        resolvePut = resolve;
      }),
    );
    const store = useFeatureVisibilityStore();
    await store.fetchPreferences();

    const pending = store.show("assistant");
    setAccessToken(tokenFor("user-b"));
    resolvePut({ data: { preferences: { assistant: "show" } }, error: undefined });

    expect(await pending).toBe(false);
    expect(store.preferences).toEqual({});
    expect(store.source).toBe("none");
  });

  it("still loads when subscribing to auth changes throws on blocked storage", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage blocked");
    });
    apiGet.mockResolvedValue({ data: { preferences: { assistant: "hide" } }, error: undefined });
    const store = useFeatureVisibilityStore();

    await store.fetchPreferences();

    expect(store.source).toBe("server");
    expect(store.preferences).toEqual({ assistant: "hide" });
    expect(console.warn).toHaveBeenCalled();
  });

  it("treats an unreadable token helper as the no-principal bucket", async () => {
    getToken.mockImplementationOnce(() => {
      throw new Error("storage blocked");
    });
    apiGet.mockResolvedValue({ data: { preferences: {} }, error: undefined });
    const store = useFeatureVisibilityStore();

    await store.fetchPreferences();

    expect(store.source).toBe("server");
  });
});
