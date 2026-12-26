import { describe, it, expect } from 'vitest'
import { bucketClass, provenanceClass, stateClass } from '../lib/runDetailClasses'

describe('runDetailClasses', () => {
  it('maps seam coverage states and falls back to muted', () => {
    expect(stateClass('enforced')).toBe('bg-success/10 text-success-text')
    expect(stateClass('degraded')).toBe('bg-warning/10 text-warning-text')
    expect(stateClass('not_applicable')).toBe('bg-muted text-muted-foreground')
    expect(stateClass('unknown')).toBe('bg-muted text-muted-foreground')
  })

  it('maps seam coverage provenance values and falls back to muted', () => {
    expect(provenanceClass('attested')).toBe('bg-success/10 text-success-text')
    expect(provenanceClass('observed')).toBe('bg-info/10 text-info-text')
    expect(provenanceClass('derived')).toBe('bg-muted text-muted-foreground')
    expect(provenanceClass('reported')).toBe('bg-warning/10 text-warning-text')
    expect(provenanceClass('unknown')).toBe('bg-muted text-muted-foreground')
  })

  it('maps guardrail bucket keys and falls back to muted', () => {
    expect(bucketClass('evaluated')).toBe('bg-muted text-muted-foreground')
    expect(bucketClass('passed')).toBe('bg-success/10 text-success-text')
    expect(bucketClass('violated')).toBe('bg-destructive/10 text-destructive-text')
    expect(bucketClass('observed')).toBe('bg-warning/10 text-warning-text')
    expect(bucketClass('errored')).toBe('bg-destructive/10 text-destructive-text')
    expect(bucketClass('redacted')).toBe('bg-redaction-marker/10 text-redaction-marker-text')
    expect(bucketClass('skipped')).toBe('bg-muted text-muted-foreground')
    expect(bucketClass('unknown')).toBe('bg-muted text-muted-foreground')
  })
})
