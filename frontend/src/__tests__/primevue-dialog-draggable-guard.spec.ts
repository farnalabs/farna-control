/**
 * Guard test: every PrimeVue `<Dialog>` usage disables dragging (FAR-3343).
 *
 * PrimeVue 4.5.5 defaults `draggable` to true. Its header mousedown handler
 * (`initDrag`) dereferences `this.container.style`, and Vue clears that container
 * template ref at the start of the leave transition while the header is still in
 * the DOM. A mousedown on a closing dialog therefore throws
 * `TypeError: Cannot read properties of null (reading 'style')`. FAR-3333 fixed
 * `FormDialog.vue`; this guard stops a raw `<Dialog>` from shipping without
 * `:draggable="false"`.
 *
 * Only templates are scanned, with `<script>`/`<style>` blocks and HTML comments
 * stripped, and only `.vue` files outside `__tests__` so a spec's stubs and
 * fixtures are not product surfaces. Native `<dialog>` elements are lowercase
 * and are not matched.
 */
import { describe, it, expect } from 'vitest'
import { readdirSync, readFileSync, statSync } from 'fs'
import { join, relative, extname, sep } from 'path'
import { stripNonTemplateBlocks } from '../test-utils/design-system-detectors'

const SRC_DIR = join(__dirname, '..')

/**
 * Files temporarily out of the scan because a separate in-flight PR owns their
 * `:draggable="false"` fix. FAR-3333 (PR #4347) fixes `FormDialog.vue`; this
 * sweep must not edit that file while #4347 is unmerged. Once #4347 lands this
 * set must be emptied - `FormDialog.vue` sets the prop and passes naturally.
 */
const PENDING_OTHER_PR = new Set(['components/shared/FormDialog.vue'])

/** A PrimeVue `<Dialog>` opening tag (case-sensitive; native `<dialog>` is lowercase). */
const DIALOG_OPEN_TAG = /<Dialog(?=[\s/>])/g

/** Every `<Dialog ...>` opening tag, quote-aware so a `>` inside a value is safe. */
function dialogOpeningTags(template: string): Array<{ tag: string; line: number }> {
  const tags: Array<{ tag: string; line: number }> = []
  for (const match of template.matchAll(DIALOG_OPEN_TAG)) {
    let index = match.index + match[0].length
    let quote: string | null = null
    while (index < template.length) {
      const char = template[index]
      if (quote !== null) {
        if (char === quote) quote = null
      } else if (char === '"' || char === "'") {
        quote = char
      } else if (char === '>') {
        break
      }
      index += 1
    }
    const tag = template.slice(match.index, index + 1)
    tags.push({ tag, line: template.slice(0, match.index).split('\n').length })
  }
  return tags
}

/** A `:draggable="false"` binding (either quote style, optional whitespace). */
const DRAGGABLE_FALSE = /(?<![-\w]):draggable\s*=\s*(?:"false"|'false')/

/** Offending `<Dialog>` tags in one component source, with their line numbers. */
function dialogsWithoutDraggableFalse(source: string): Array<{ tag: string; line: number }> {
  const template = stripNonTemplateBlocks(source, { preserveLines: true })
  return dialogOpeningTags(template).filter(({ tag }) => !DRAGGABLE_FALSE.test(tag))
}

function walkVue(dir: string): string[] {
  const files: string[] = []
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry)
    if (statSync(full).isDirectory()) {
      files.push(...walkVue(full))
    } else if (extname(full) === '.vue') {
      files.push(full)
    }
  }
  return files
}

function scannedFiles(): string[] {
  return walkVue(SRC_DIR).filter((file) => {
    const relPath = relative(SRC_DIR, file).split(sep).join('/')
    if (relPath.startsWith('__tests__/')) return false
    return !PENDING_OTHER_PR.has(relPath)
  })
}

describe('PrimeVue Dialog drag guard (FAR-3343)', () => {
  it('detects a Dialog tag without the false draggable binding', () => {
    expect(dialogsWithoutDraggableFalse('<template><Dialog v-model:visible="open" /></template>')).toHaveLength(1)
    expect(
      dialogsWithoutDraggableFalse('<template><Dialog :draggable="true" v-model:visible="open" /></template>'),
    ).toHaveLength(1)
    expect(
      dialogsWithoutDraggableFalse('<template><Dialog draggable="false" v-model:visible="open" /></template>'),
    ).toHaveLength(1)
  })

  it('accepts a Dialog tag with :draggable="false" in either quote style', () => {
    expect(
      dialogsWithoutDraggableFalse('<template><Dialog v-model:visible="open" :draggable="false" /></template>'),
    ).toHaveLength(0)
    expect(
      dialogsWithoutDraggableFalse("<template><Dialog v-model:visible=\"open\" :draggable='false' /></template>"),
    ).toHaveLength(0)
  })

  it('ignores native dialog elements and non-template text', () => {
    expect(dialogsWithoutDraggableFalse('<template><dialog open>Native</dialog></template>')).toHaveLength(0)
    expect(dialogsWithoutDraggableFalse('<template><!-- <Dialog v-model:visible="open" /> --></template>')).toHaveLength(0)
    expect(
      dialogsWithoutDraggableFalse('<template><div /></template><script>const t = \'<Dialog />\'</script>'),
    ).toHaveLength(0)
  })

  it('reports the source line of an offending multi-line Dialog tag', () => {
    const source = ['<template>', '  <div>', '    <Dialog', '      v-model:visible="open"', '    />', '  </div>', '</template>'].join('\n')
    const offenders = dialogsWithoutDraggableFalse(source)
    expect(offenders).toHaveLength(1)
    expect(offenders[0].line).toBe(3)
  })

  it('every PrimeVue Dialog usage disables dragging', () => {
    const offenders: string[] = []
    for (const file of scannedFiles()) {
      const relPath = `frontend/src/${relative(SRC_DIR, file).split(sep).join('/')}`
      for (const { tag, line } of dialogsWithoutDraggableFalse(readFileSync(file, 'utf-8'))) {
        offenders.push(`${relPath}:${line}: ${tag.replaceAll(/\s+/g, ' ')}`)
      }
    }
    expect(offenders, 'PrimeVue Dialog tags without :draggable="false" (FAR-3343):').toEqual([])
  })
})
