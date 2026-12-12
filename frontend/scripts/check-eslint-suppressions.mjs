#!/usr/bin/env node
// Ratchet for the `@typescript-eslint/no-explicit-any` bulk-suppression baseline.
//
// The rule is an error (eslint.config.mjs), and the pre-existing `any` usages
// are held by ESLint's bulk suppressions file (eslint-suppressions.json) so the
// existing casts do not block every change. That baseline may only SHRINK
// except to re-snapshot a `any` that landed on main while this PR was open:
// this script fails when the suppression count grows past the committed
// BASELINE, which is how a new `any` cannot be silently grandfathered in.
//
// Regenerating after a legitimate removal:
//   pnpm exec eslint src tests/visual-baseline tests/e2e \
//     --prune-suppressions --suppressions-location eslint-suppressions.json
// then lower BASELINE to the new count.

import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const RULE = '@typescript-eslint/no-explicit-any'

// The committed baseline. Lower it whenever suppressions are pruned; never raise
// it to admit a new `any` introduced by this change — fix the cast instead.
// It may only rise to re-snapshot main after a `any` landed on main while this
// PR was open (the snapshot below is the true current count, not a new admission).
const BASELINE = 1648

const frontendRoot = join(dirname(fileURLToPath(import.meta.url)), '..')
const suppressionsPath = join(frontendRoot, 'eslint-suppressions.json')

const fail = (message) => {
  console.error(`check-eslint-suppressions: ${message}`)
  process.exitCode = 1
}

let suppressions
try {
  suppressions = JSON.parse(readFileSync(suppressionsPath, 'utf8'))
} catch (error) {
  fail(`cannot read ${suppressionsPath}: ${error.message}`)
  process.exit()
}

const counts = new Map()
let total = 0
for (const [file, rules] of Object.entries(suppressions)) {
  for (const [rule, entry] of Object.entries(rules ?? {})) {
    const count = Number(entry?.count ?? 0)
    counts.set(rule, (counts.get(rule) ?? 0) + count)
    if (rule === RULE) total += count
    else console.error(`check-eslint-suppressions: unexpected suppressed rule "${rule}" in ${file}`)
  }
}

for (const rule of counts.keys()) {
  if (rule !== RULE) {
    fail(`suppressions file contains rules other than ${RULE}; only that rule may be suppressed`)
  }
}

console.log(
  `check-eslint-suppressions: ${total} ${RULE} suppression(s); baseline ${BASELINE}`,
)

if (total > BASELINE) {
  fail(
    `suppression count grew from ${BASELINE} to ${total}. ` +
      'Remove the new explicit `any` instead of suppressing it, or prune stale suppressions.',
  )
} else if (total < BASELINE) {
  console.log(
    `check-eslint-suppressions: ${BASELINE - total} suppression(s) pruned; ` +
      `lower BASELINE to ${total} to lock the gain in.`,
  )
}
