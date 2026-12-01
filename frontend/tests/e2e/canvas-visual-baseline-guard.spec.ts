import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { expect, test } from '@playwright/test'

/**
 * Guard the canvas visual baselines against two failure classes:
 *
 * 1. A vacuous theme axis. The canvas snapshots are captured once per
 *    `(state, viewport, theme, project, platform)`. The light and dark captures
 *    exercise different CSS (`:root` dark values vs the `.light` overrides in
 *    `style.css`), so for a given `(state, viewport, project, platform)` the two
 *    committed PNGs MUST differ. When the theme was pinned from an init script
 *    the parser overwrote it, every "light" capture silently rendered the dark
 *    palette, and all 32 baselines pinned the same (dark) render.
 *
 * 2. Baselines that no longer match the snapshot path Playwright looks up.
 *    Playwright's default snapshot path template injects the RUNNING project
 *    name and the platform
 *    (`<spec>-snapshots/<arg>-<project>-<platform>.png`), so partitioning or
 *    renaming a project renames EVERY expected baseline. Observed 2026-12-01:
 *    FAR-2704 added the `smoke`/`full` projects, the committed files were still
 *    `canvas-*-linux.png`, and all 12 canvas captures failed with
 *    "A snapshot doesn't exist ... writing actual" — a repository-wide failure
 *    that blocked every PR admitted to the merge train, not a property of any
 *    PR. A project name hardcoded here would have missed the rename in the
 *    other direction (a baseline whose project is not configured at all), so
 *    this guard validates the committed project segment against Playwright's
 *    configured project list and against the project actually running.
 *
 * Runs as part of the `@visual` set (`test:e2e:visual`), so the same CI step
 * that compares the snapshots also proves the pair is meaningful and its
 * filename is the one Playwright will compare. Reads the committed files
 * directly: no browser, no app.
 */

const SNAPSHOT_DIR = join(process.cwd(), 'tests', 'e2e', 'canvas.visual.spec.ts-snapshots')

// `state` contains hyphens (e.g. `six-node-types`); the viewport and theme are a
// fixed enumeration, so anchor those and let state be greedy. The trailer that
// follows the theme is Playwright's `{-projectName}{-snapshotSuffix}` pair. A
// project name may itself contain a hyphen (`full-v2`), so the trailer is split
// at its LAST hyphen: everything before it is the project, the last segment is
// the platform (`linux`, `darwin`, `win32`).
const BASELINE = /^canvas-(?<state>.+)-(?<viewport>desktop|mobile)-(?<theme>light|dark)-(?<trailer>[a-z0-9-]+)\.png$/

interface BaselinePair {
  key: string
  project: string
  light: string
  dark: string
}

function splitTrailer(trailer: string): { project: string; platform: string } {
  const separator = trailer.lastIndexOf('-')
  if (separator === -1) return { project: '', platform: trailer }
  return { project: trailer.slice(0, separator), platform: trailer.slice(separator + 1) }
}

function collectPairs(): BaselinePair[] {
  const files = readdirSync(SNAPSHOT_DIR)
  const grouped = new Map<string, { project: string; light?: string; dark?: string }>()
  const unparseable: string[] = []
  for (const file of files) {
    const match = BASELINE.exec(file)
    if (!match?.groups) {
      // A canvas PNG that the guard cannot parse would be silently excluded
      // from both checks, so surface it instead of skipping it.
      if (file.startsWith('canvas-') && file.endsWith('.png')) unparseable.push(file)
      continue
    }
    const { state, viewport, theme, trailer } = match.groups
    const { project, platform } = splitTrailer(trailer)
    const key = `${state}-${viewport}-${project}-${platform}`
    const entry = grouped.get(key) ?? { project }
    entry[theme as 'light' | 'dark'] = file
    grouped.set(key, entry)
  }
  expect(unparseable, 'canvas baseline filenames do not match the Playwright snapshot path shape').toEqual([])

  const pairs: BaselinePair[] = []
  for (const [key, entry] of grouped) {
    // A group with only one theme is itself a defect: the pair cannot be
    // verified, so surface it as an explicit failure rather than skipping it.
    expect(entry.light, `missing light baseline for ${key}`).toBeTruthy()
    expect(entry.dark, `missing dark baseline for ${key}`).toBeTruthy()
    pairs.push({ key, project: entry.project, light: entry.light!, dark: entry.dark! })
  }
  return pairs
}

test.describe('Canvas visual baselines', { tag: '@visual' }, () => {
  test('every light/dark baseline pair pins a different render', { tag: '@visual' }, () => {
    // `test.info()` avoids destructuring an empty fixtures object while still
    // giving the guard the running project and Playwright's full config.
    const testInfo = test.info()
    const pairs = collectPairs()
    expect(pairs.length, 'no canvas baseline pairs found').toBeGreaterThan(0)

    // Playwright looks up `<arg>-<project>-<platform>.png` for the project it is
    // running, so a baseline tagged with a project Playwright is not configured
    // with is never compared: every capture fails with "A snapshot doesn't
    // exist ... writing actual". Check the committed project segment against the
    // configured projects first so that class fails HERE, with the cause named,
    // instead of as a dozen opaque snapshot errors.
    const configuredProjects = testInfo.config.projects.map((project) => project.name)
    const unknownProjects = pairs.filter((pair) => !configuredProjects.includes(pair.project))
    expect(
      unknownProjects.map((pair) => `${pair.key} (project "${pair.project}")`),
      'canvas baselines name a Playwright project that is not configured. Playwright looks for ' +
        `"<arg>-<project>-<platform>.png"; rename these baselines to a configured project ` +
        `(${configuredProjects.join(', ')}) or they all fail with "A snapshot doesn't exist".`,
    ).toEqual([])

    // The project this spec runs in must own baselines for every pair; a project
    // partition that adds a project without baselines makes every capture in it
    // fail the same way.
    const currentProjectPairs = pairs.filter((pair) => pair.project === testInfo.project.name)
    expect(
      currentProjectPairs.length,
      `no canvas baselines carry the running project "${testInfo.project.name}" ` +
        `(baselines exist for: ${[...new Set(pairs.map((pair) => pair.project || '<none>'))].join(', ')}). ` +
        `Every canvas capture in this project fails with "A snapshot doesn't exist ... writing actual".`,
    ).toBeGreaterThan(0)

    const identical = currentProjectPairs.filter((pair) =>
      readFileSync(join(SNAPSHOT_DIR, pair.light)).equals(readFileSync(join(SNAPSHOT_DIR, pair.dark))),
    )

    expect(
      identical.map((pair) => pair.key),
      'light and dark baselines are byte-identical, so the theme axis is vacuous',
    ).toEqual([])
  })
})
