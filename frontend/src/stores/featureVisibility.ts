import { defineStore } from "pinia";
import { ref } from "vue";
import { api, getAccessToken } from "../lib/api/client";
import { onAuthChange } from "../lib/api/auth";
import { principalSubject } from "../lib/jwt";
import { withTimeout } from "../lib/asyncUtils";
import type {
  FeatureVisibilityPreference,
  FeatureVisibilityValue,
} from "../composables/featureEnablement";

export type { FeatureVisibilityPreference, FeatureVisibilityValue };

/**
 * Caller-scoped personal sidebar visibility preferences:
 * `GET /api/v1/me/feature-visibility` returns `{ preferences: { <flag>: "hide" | "show" } }`
 * and `PUT /api/v1/me/feature-visibility/{flag_name}` replaces one entry with
 * `hide` / `show` / `inherit`.
 *
 * The map is CLIENT-ONLY visibility state: it never changes whether a feature
 * is allowed (the router guard and server enforcement are untouched). A failed
 * read fails OPEN — the map stays empty, every flag resolves to `none`
 * (inherit), and the sidebar follows the organisation default instead of
 * hiding every feature-flagged item.
 */

interface FeatureVisibilityResponse {
  preferences?: Record<string, string>;
}

interface ApiResult<T> {
  data?: T;
  error?: unknown;
}

const REQUEST_TIMEOUT_MS = 15000;

function isVisibilityValue(value: unknown): value is FeatureVisibilityValue {
  return value === "hide" || value === "show";
}

/** Keep only the two valid stored values; anything else reads as absent. */
function normalizePreferences(raw: Record<string, unknown>): Record<string, FeatureVisibilityValue> {
  const result: Record<string, FeatureVisibilityValue> = {};
  for (const [flag, value] of Object.entries(raw)) {
    if (isVisibilityValue(value)) result[flag] = value;
  }
  return result;
}

function readPrincipalSubject(): string | null {
  try {
    return principalSubject(getAccessToken());
  } catch {
    // Storage/token helper unavailable: share the `null` bucket.
    return null;
  }
}

function readPreferences(data: FeatureVisibilityResponse | undefined): Record<string, FeatureVisibilityValue> | null {
  const prefs = data?.preferences;
  if (!prefs || typeof prefs !== "object") return null;
  return normalizePreferences(prefs);
}

export const useFeatureVisibilityStore = defineStore("featureVisibility", () => {
  const preferences = ref<Record<string, FeatureVisibilityValue>>({});
  // 'none' = not attempted, 'server' = loaded, 'unavailable' = the read
  // settled without a payload (map stays inherit until refetchPreferences
  // clears the unavailable state and retries the read).
  const source = ref<"none" | "server" | "unavailable">("none");
  let fetchPromise: Promise<void> | null = null;
  // Bumped on a principal change so a response in flight across the switch can
  // never be applied to the new account.
  let generation = 0;
  let principalSub: string | null = null;
  let stopAuthListener: (() => void) | null = null;

  /**
   * The personal map belongs to ONE account. A same-SPA account switch (or
   * logout) must drop it, while a token refresh for the same principal keeps
   * it — the same rule `planStore`'s caller-permissions read follows.
   */
  function resetForPrincipal(): void {
    generation += 1;
    preferences.value = {};
    source.value = "none";
    fetchPromise = null;
  }

  function ensurePrincipalListener(): void {
    if (stopAuthListener) return;
    principalSub = readPrincipalSubject();
    try {
      stopAuthListener = onAuthChange((token) => {
        const nextSub = principalSubject(token);
        if (nextSub === principalSub) return;
        principalSub = nextSub;
        resetForPrincipal();
      });
    } catch (err) {
      // Best effort: a storage-blocked browser throws while subscribing. The
      // read still proceeds; the store just cannot observe a later switch.
      console.warn("[featureVisibility] Could not subscribe to auth changes", err);
      stopAuthListener = () => {};
    }
  }

  function failOpen(reason: string, detail: unknown): void {
    source.value = "unavailable";
    console.warn(`[featureVisibility] ${reason} - using organisation defaults`, detail);
  }

  async function fetchPreferences(): Promise<void> {
    if (source.value !== "none") return;
    if (fetchPromise) return fetchPromise;
    ensurePrincipalListener();
    const request = doFetch();
    fetchPromise = request;
    try {
      await request;
    } finally {
      if (fetchPromise === request) fetchPromise = null;
    }
  }

  async function refetchPreferences(): Promise<void> {
    source.value = "none";
    fetchPromise = null;
    await fetchPreferences();
  }

  async function doFetch(): Promise<void> {
    const requestGeneration = generation;
    let outcome: { ok: true; res: ApiResult<FeatureVisibilityResponse> } | { ok: false; err: unknown };
    try {
      outcome = {
        ok: true,
        res: await withTimeout(
          api.GET("/api/v1/me/feature-visibility"),
          REQUEST_TIMEOUT_MS,
          "Feature visibility request",
        ) as ApiResult<FeatureVisibilityResponse>,
      };
    } catch (err) {
      outcome = { ok: false, err };
    }
    // A principal switch while the request was in flight owns the new state;
    // this response is stale and must not touch it.
    if (requestGeneration !== generation) return;
    if (!outcome.ok) {
      failOpen("request failed", outcome.err);
      return;
    }
    if (outcome.res.error) {
      failOpen("request returned an error", outcome.res.error);
      return;
    }
    const loaded = readPreferences(outcome.res.data);
    if (loaded === null) {
      failOpen("request settled without preferences", null);
      return;
    }
    preferences.value = loaded;
    source.value = "server";
  }

  function preferenceFor(flag: string): FeatureVisibilityPreference {
    const value = preferences.value[flag];
    return isVisibilityValue(value) ? value : "none";
  }

  async function setPreference(
    flag: string,
    value: FeatureVisibilityValue | "inherit",
  ): Promise<boolean> {
    const requestGeneration = generation;
    let res: ApiResult<FeatureVisibilityResponse>;
    try {
      res = (await withTimeout(
        api.PUT("/api/v1/me/feature-visibility/{flag_name}", {
          params: { path: { flag_name: flag } },
          body: { value },
        }),
        REQUEST_TIMEOUT_MS,
        "Feature visibility update",
      )) as ApiResult<FeatureVisibilityResponse>;
    } catch (err) {
      console.warn("[featureVisibility] Failed to update preference", err);
      return false;
    }
    // A principal switch while the write was in flight owns the new state;
    // this response must not repopulate the cleared map.
    if (requestGeneration !== generation) return false;
    if (res.error) {
      console.warn("[featureVisibility] Failed to update preference", res.error);
      return false;
    }
    const updated = readPreferences(res.data);
    if (updated === null) {
      console.warn("[featureVisibility] Update returned no preferences; keeping the previous map");
      return false;
    }
    preferences.value = updated;
    source.value = "server";
    return true;
  }

  function show(flag: string): Promise<boolean> {
    return setPreference(flag, "show");
  }

  function hide(flag: string): Promise<boolean> {
    return setPreference(flag, "hide");
  }

  function reset(flag: string): Promise<boolean> {
    return setPreference(flag, "inherit");
  }

  return {
    preferences,
    source,
    fetchPreferences,
    refetchPreferences,
    preferenceFor,
    setPreference,
    show,
    hide,
    reset,
  };
});
