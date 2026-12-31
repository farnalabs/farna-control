export type CapabilityDelta = Record<string, string>

export function capabilityDeltaKey(delta: CapabilityDelta, index: number): string {
  return `${delta.port ?? ''}-${delta.capability ?? ''}-${index}`
}
