/**
 * Tailwind badge classes for the run-detail seam coverage and guardrail
 * buckets. Extracted from RunDetailView.vue to keep the view within its
 * complexity line budget.
 */
export function stateClass(state: string): string {
  const classes: Record<string, string> = {
    enforced: 'bg-success/10 text-success-text',
    degraded: 'bg-warning/10 text-warning-text',
    not_applicable: 'bg-muted text-muted-foreground',
  }
  return classes[state] || 'bg-muted text-muted-foreground'
}

export function provenanceClass(provenance: string): string {
  const classes: Record<string, string> = {
    attested: 'bg-success/10 text-success-text',
    observed: 'bg-info/10 text-info-text',
    derived: 'bg-muted text-muted-foreground',
    reported: 'bg-warning/10 text-warning-text',
  }
  return classes[provenance] || 'bg-muted text-muted-foreground'
}

export function bucketClass(key: string): string {
  const classes: Record<string, string> = {
    evaluated: 'bg-muted text-muted-foreground',
    passed: 'bg-success/10 text-success-text',
    violated: 'bg-destructive/10 text-destructive-text',
    observed: 'bg-warning/10 text-warning-text',
    errored: 'bg-destructive/10 text-destructive-text',
    redacted: 'bg-redaction-marker/10 text-redaction-marker-text',
    skipped: 'bg-muted text-muted-foreground',
  }
  return classes[key] || 'bg-muted text-muted-foreground'
}
