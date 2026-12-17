import { describe, it, expect } from "vitest";
import {
  computeFeatureState,
  isFeatureAllowed,
  isFeatureVisibleInSidebar,
  validFlagPosition,
  type FeatureEntitlementInput,
  type FeatureFlagStateInput,
  type FeatureState,
} from "../composables/featureEnablement";

const granted: FeatureEntitlementInput[] = [
  { granted: true, flags: ["sso"] },
];
const notGranted: FeatureEntitlementInput[] = [
  { granted: false, flags: ["sso"] },
];

function flag(overrides: Partial<FeatureFlagStateInput> = {}): FeatureFlagStateInput {
  return {
    name: "webhook_notification_log",
    currently_active: true,
    source: "default",
    ...overrides,
  };
}

describe("validFlagPosition", () => {
  it("accepts the three organisation positions and rejects anything else", () => {
    expect(validFlagPosition("off")).toBe("off");
    expect(validFlagPosition("available")).toBe("available");
    expect(validFlagPosition("on")).toBe("on");
    expect(validFlagPosition(null)).toBeNull();
    expect(validFlagPosition(undefined)).toBeNull();
    expect(validFlagPosition("inherit")).toBeNull();
  });
});

describe("computeFeatureState", () => {
  it("returns not_licensed when the covering entitlement is not granted", () => {
    expect(computeFeatureState(flag({ name: "sso", currently_active: false }), notGranted, "on")).toBe(
      "not_licensed",
    );
  });

  it("ignores a malformed entitlement whose flags is not a list", () => {
    const malformed = [{ granted: false, flags: null }] as unknown as FeatureEntitlementInput[];

    expect(computeFeatureState(flag({ name: "sso" }), malformed, "on")).toBe("on");
  });

  it("returns not_available when the instance switched the flag off", () => {
    expect(
      computeFeatureState(flag({ currently_active: false, source: "instance" }), [], "on"),
    ).toBe("not_available");
  });

  it("does not treat an instance-sourced ACTIVE flag as unavailable", () => {
    expect(
      computeFeatureState(flag({ currently_active: true, source: "instance" }), [], "available"),
    ).toBe("available");
  });

  it("maps the organisation position to off / available / on", () => {
    expect(computeFeatureState(flag({ currently_active: false }), [], "off")).toBe("off");
    expect(computeFeatureState(flag({ currently_active: true }), [], "available")).toBe(
      "available",
    );
    expect(computeFeatureState(flag({ currently_active: true }), [], "on")).toBe("on");
  });

  it("falls back to currently_active when no organisation position is set", () => {
    expect(computeFeatureState(flag({ currently_active: true }), granted, null)).toBe("on");
    expect(computeFeatureState(flag({ currently_active: false }), [], null)).toBe("off");
  });
});

describe("isFeatureAllowed", () => {
  it("allows only On and Available", () => {
    expect(isFeatureAllowed("on")).toBe(true);
    expect(isFeatureAllowed("available")).toBe(true);
    expect(isFeatureAllowed("off")).toBe(false);
    expect(isFeatureAllowed("not_available")).toBe(false);
    expect(isFeatureAllowed("not_licensed")).toBe(false);
  });
});

describe("isFeatureVisibleInSidebar", () => {
  it("hides a feature the person explicitly hid, even when On", () => {
    expect(isFeatureVisibleInSidebar("on", "hide")).toBe(false);
  });

  it("shows an allowed feature the person chose to show, including Available", () => {
    expect(isFeatureVisibleInSidebar("on", "show")).toBe(true);
    expect(isFeatureVisibleInSidebar("available", "show")).toBe(true);
  });

  it("follows the organisation position when there is no preference", () => {
    expect(isFeatureVisibleInSidebar("on", "none")).toBe(true);
    expect(isFeatureVisibleInSidebar("available", "none")).toBe(false);
    expect(isFeatureVisibleInSidebar("off", "none")).toBe(false);
  });

  it("never lets a show preference widen access to a disallowed feature", () => {
    const disallowed: FeatureState[] = ["off", "not_available", "not_licensed"];
    for (const state of disallowed) {
      expect(isFeatureVisibleInSidebar(state, "show")).toBe(false);
    }
  });
});
