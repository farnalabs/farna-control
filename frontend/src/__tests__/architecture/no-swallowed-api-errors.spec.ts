/**
 * Guard test: an openapi-fetch result's `error` must be handled (FAR-3797).
 *
 * `api.GET/POST/PUT/PATCH/DELETE` (frontend/src/lib/api/client.ts) is an
 * openapi-fetch client. openapi-fetch RESOLVES HTTP 4xx/5xx responses as
 * `{ data: undefined, error, response }` — it never throws — so a `try/catch`
 * around a call catches only transport failures, and reading `data` alone
 * turns a server error into a silent no-op or a stale/empty view. This spec
 * stops the pattern coming back.
 *
 * What counts as handled (any one of):
 *  - the result flows into `throwOnError(...)` (lib/api/formatError.ts), or
 *  - its `error` is read: `result.error`, `result.response`,
 *    `if (error)` after destructuring `{ error }` (the binding must actually be
 *    used), `throwOnError(result)`, or the result variable is passed to a
 *    helper that reads the error on its parameter (a same-file helper is
 *    resolved from its body; imported helpers known to read `error` are
 *    `useDataFetch`, `submit`, `runRequest` and `settlePlanSource`),
 *  - it is an element of `Promise.all([...])` whose destructured binding (or
 *    array variable) has its error read, or
 *  - it flows through a value-preserving wrapper: `await`, parentheses, type
 *    assertions, `withTimeout` / `withRequestDeadline` (both return the
 *    promise's value unchanged), `.catch` / `.finally` (rejection-only), or a
 *    `.then` callback that reads `error`/`response` on its parameter.
 *
 * Anything else is a swallow: `const { data } = await api.GET(...)` in a
 * try/catch, a result assigned to a variable whose error is never read, a
 * `.then(r => r.data)` that drops the error, or a result discarded entirely
 * (`await withTimeout(() => api.PUT(...))`). When the scanner cannot follow a
 * value it fails CLOSED (reports the site) rather than assuming it is handled.
 *
 * Scope: `api.<VERB>(...)` call expressions in `frontend/src` product code
 * (script blocks of `.vue` files, `.ts`/`.js` files). Excluded by design:
 * tests (`__tests__/**`, `*.spec.*`, `*.test.*`), `test-utils/**` and the
 * generated `lib/api/schema.ts`. Not covered: aliases of the `api` object and
 * `useApi()` (the latter throws on non-2xx, so it has no envelope error).
 *
 * The allowlist is per-file with a recorded site count: an entry tolerates
 * only the documented intentional best-effort sites in that file, so a NEW
 * swallow in an allowlisted file still fails, and an entry whose site count
 * changed (fixed, removed, or added) fails as stale.
 */
import { describe, it, expect } from 'vitest'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative, extname, sep } from 'node:path'
import * as ts from 'typescript'
import { extractScriptBlocks } from '../../test-utils/complexity-measure'

/** Vitest runs with `frontend/` as the working directory. */
const SRC_DIR = join(__dirname, '..', '..')

const API_METHODS = new Set(['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
/** Helpers that return the wrapped promise's value (or factory result) unchanged. */
const TRANSPARENT_HELPERS = new Set(['withTimeout', 'withRequestDeadline'])
/**
 * Imported helpers whose implementation reads `result.error` (and surfaces or
 * records it). Same-file helpers are resolved from their body; these four are
 * declared here because they live in other modules:
 *  - `useDataFetch` throws when `result.error` is set (composables/useDataFetch.ts)
 *  - `submit` reads `error` and sets the panel's error state (ScimRejectedWritesPanel.vue)
 *  - `runRequest` reads `result.error` into the store's error state (stores/productAnalyticsStore.ts)
 *  - `settlePlanSource` delegates to `apply*Payload`, which pushes `res.error` to apiErrors (stores/planStore.ts)
 */
const ERROR_READING_HELPERS = new Set(['useDataFetch', 'submit', 'runRequest', 'settlePlanSource'])
const EXCLUDED_DIRS = new Set(['__tests__', 'test-utils', 'node_modules'])
const EXCLUDED_FILES = new Set(['lib/api/schema.ts'])

export interface SwallowedApiCall {
  file: string
  line: number
  method: string
  reason: string
}

interface ScanResult {
  total: number
  violations: SwallowedApiCall[]
}

type FunctionNode =
  | ts.ArrowFunction
  | ts.FunctionExpression
  | ts.FunctionDeclaration
  | ts.MethodDeclaration
  | ts.ConstructorDeclaration
  | ts.GetAccessorDeclaration
  | ts.SetAccessorDeclaration

interface Verdict {
  handled: boolean
  reason: string
}

const discarded = (reason: string): Verdict => ({ handled: false, reason })
const handledBy = (reason: string): Verdict => ({ handled: true, reason })

function isFunctionLike(node: ts.Node): node is FunctionNode {
  return (
    ts.isArrowFunction(node) ||
    ts.isFunctionExpression(node) ||
    ts.isFunctionDeclaration(node) ||
    ts.isMethodDeclaration(node) ||
    ts.isConstructorDeclaration(node) ||
    ts.isGetAccessorDeclaration(node) ||
    ts.isSetAccessorDeclaration(node)
  )
}

function isApiCall(node: ts.Node): node is ts.CallExpression {
  if (!ts.isCallExpression(node)) return false
  const callee = node.expression
  if (!ts.isPropertyAccessExpression(callee)) return false
  if (!ts.isIdentifier(callee.expression) || callee.expression.text !== 'api') return false
  return API_METHODS.has(callee.name.text)
}

function enclosingFunction(node: ts.Node): FunctionNode | null {
  let cur: ts.Node | undefined = node.parent
  while (cur) {
    if (isFunctionLike(cur)) return cur
    cur = cur.parent
  }
  return null
}

function enclosingScope(node: ts.Node): ts.Node {
  return enclosingFunction(node) ?? node.getSourceFile()
}

/** Local identifier bound to the `error` property of an object binding pattern, if any. */
function objectErrorBindingName(pattern: ts.ObjectBindingPattern): string | null {
  for (const element of pattern.elements) {
    if (ts.isOmittedExpression(element)) continue
    const propertyName = element.propertyName
      ? ts.isIdentifier(element.propertyName) ? element.propertyName.text : null
      : ts.isIdentifier(element.name) ? element.name.text : null
    if (propertyName === 'error' && ts.isIdentifier(element.name)) return element.name.text
  }
  return null
}

/** True when the identifier is a value reference (not a property name, declaration or binding). */
function isReferenceIdentifier(id: ts.Identifier): boolean {
  const p = id.parent
  if (ts.isPropertyAccessExpression(p) && p.name === id) return false
  if (ts.isPropertyAssignment(p) && p.name === id) return false
  if (ts.isBindingElement(p) && (p.name === id || p.propertyName === id)) return false
  if (ts.isVariableDeclaration(p) && p.name === id) return false
  if (
    (ts.isFunctionDeclaration(p) || ts.isFunctionExpression(p) || ts.isMethodDeclaration(p) || ts.isClassDeclaration(p)) &&
    p.name === id
  ) {
    return false
  }
  if (ts.isParameter(p) && p.name === id) return false
  if (ts.isLabeledStatement(p) || ts.isBreakOrContinueStatement(p)) return false
  return true
}

function identifierUsedIn(
  scope: ts.Node,
  name: string,
  fromPos: number,
  match: (ref: ts.Identifier) => boolean,
): boolean {
  let found = false
  const visit = (node: ts.Node): void => {
    if (found) return
    if (ts.isIdentifier(node) && node.text === name && isReferenceIdentifier(node)) {
      if (node.getStart() > fromPos && match(node)) {
        found = true
        return
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(scope)
  return found
}

function helperCallName(call: ts.CallExpression): string {
  if (ts.isIdentifier(call.expression)) return call.expression.text
  if (ts.isPropertyAccessExpression(call.expression)) return call.expression.name.text
  return ''
}

function isPromiseAllCall(call: ts.CallExpression): boolean {
  const text = call.expression.getText().replace(/\s+/g, '')
  return text === 'Promise.all' || text === 'Promise.allSettled'
}

/** Does `fn` read the error of its parameter at `paramIndex` (directly or via its call result)? */
function functionReadsErrorOnParam(fn: FunctionNode, paramIndex: number): boolean {
  const param = fn.parameters[paramIndex]
  if (!param || !fn.body) return false
  if (ts.isObjectBindingPattern(param.name)) return objectErrorBindingName(param.name) !== null
  if (!ts.isIdentifier(param.name)) return false
  const paramName = param.name.text
  let found = false
  const walk = (node: ts.Node): void => {
    if (found) return
    if (ts.isIdentifier(node) && node.text === paramName && isReferenceIdentifier(node)) {
      const p = node.parent
      if (ts.isPropertyAccessExpression(p) && (p.name.text === 'error' || p.name.text === 'response')) {
        found = true
        return
      }
      if (ts.isCallExpression(p) && ts.isIdentifier(p.expression) && p.expression.text === 'throwOnError') {
        found = true
        return
      }
      // `const { data, error } = param` / `= await param()`
      let up: ts.Node = node
      while (
        up.parent &&
        (ts.isAwaitExpression(up.parent) ||
          ts.isParenthesizedExpression(up.parent) ||
          ts.isAsExpression(up.parent) ||
          ts.isNonNullExpression(up.parent) ||
          ts.isSatisfiesExpression(up.parent))
      ) {
        up = up.parent
      }
      const holder = up.parent
      if (
        holder &&
        ts.isVariableDeclaration(holder) &&
        holder.initializer === up &&
        ts.isObjectBindingPattern(holder.name) &&
        objectErrorBindingName(holder.name) !== null
      ) {
        found = true
        return
      }
    }
    if (
      ts.isVariableDeclaration(node) &&
      ts.isObjectBindingPattern(node.name) &&
      objectErrorBindingName(node.name) !== null
    ) {
      let init: ts.Expression | undefined = node.initializer
      while (init && (ts.isAwaitExpression(init) || ts.isParenthesizedExpression(init) || ts.isAsExpression(init))) {
        init = init.expression
      }
      if (init && ts.isCallExpression(init) && ts.isIdentifier(init.expression) && init.expression.text === paramName) {
        found = true
        return
      }
    }
    ts.forEachChild(node, walk)
  }
  walk(fn.body)
  return found
}

function findLocalFunction(sourceFile: ts.SourceFile, name: string): FunctionNode | null {
  let found: FunctionNode | null = null
  const visit = (node: ts.Node): void => {
    if (found) return
    if (ts.isFunctionDeclaration(node) && node.name && node.name.text === name) {
      found = node
      return
    }
    if (
      ts.isVariableDeclaration(node) &&
      ts.isIdentifier(node.name) &&
      node.name.text === name &&
      node.initializer &&
      (ts.isArrowFunction(node.initializer) || ts.isFunctionExpression(node.initializer))
    ) {
      found = node.initializer
      return
    }
    ts.forEachChild(node, visit)
  }
  visit(sourceFile)
  return found
}

/** Does the helper called at `call` (argument `argIndex`) read that argument's error? */
function callHelperReadsError(call: ts.CallExpression, argIndex: number, sourceFile: ts.SourceFile): boolean {
  const name = helperCallName(call)
  if (ERROR_READING_HELPERS.has(name)) return true
  const local = findLocalFunction(sourceFile, name)
  if (local) return functionReadsErrorOnParam(local, argIndex)
  return false
}

/** Does a `.then` callback read `error` / `response` on its result parameter? */
function callbackReadsError(cb: ts.ArrowFunction | ts.FunctionExpression): boolean {
  for (let i = 0; i < cb.parameters.length; i++) {
    if (functionReadsErrorOnParam(cb, i)) return true
  }
  return false
}

function destructuredErrorUsed(pattern: ts.ObjectBindingPattern, declNode: ts.VariableDeclaration): boolean {
  const local = objectErrorBindingName(pattern)
  if (local === null) return false
  return identifierUsedIn(enclosingScope(declNode), local, declNode.getEnd(), () => true)
}

const ELEMENT_HANDLING_METHODS = new Set([
  'some',
  'every',
  'find',
  'findIndex',
  'findLast',
  'findLastIndex',
  'filter',
  'map',
  'flatMap',
  'forEach',
  'reduce',
  'reduceRight',
])

/**
 * True when a reference to a result variable is itself used to derive an
 * `.error` / `.response` read: `res.error`, `res.response`, `res.data?.error`,
 * `responses[0].error`, or an element of `responses` read in an array callback
 * such as `responses.some((r) => r.response.status === 403)`.
 * An unrelated `.error` elsewhere in the same statement (e.g.
 * `if (!res.data) return form.error`) does NOT count.
 */
function referenceReadsError(ref: ts.Identifier): boolean {
  let cur: ts.Node = ref
  while (cur.parent) {
    const parent = cur.parent
    if (
      (ts.isParenthesizedExpression(parent) ||
        ts.isAsExpression(parent) ||
        ts.isTypeAssertionExpression(parent) ||
        ts.isSatisfiesExpression(parent) ||
        ts.isNonNullExpression(parent) ||
        ts.isAwaitExpression(parent)) &&
      parent.expression === cur
    ) {
      cur = parent
      continue
    }
    if (ts.isPropertyAccessExpression(parent) && parent.expression === cur) {
      const prop = parent.name.text
      if (prop === 'error' || prop === 'response') return true
      // `request.data` / `response.data` is the payload; an `.error` read on
      // its contents is not reading the openapi-fetch envelope error.
      if (prop === 'data') return false
      const call = parent.parent
      if (ts.isCallExpression(call) && call.expression === parent) {
        const cb = call.arguments[0]
        const callback = cb && (ts.isArrowFunction(cb) || ts.isFunctionExpression(cb)) ? cb : null
        if (callback && (prop === 'then' || ELEMENT_HANDLING_METHODS.has(prop))) {
          for (let i = 0; i < callback.parameters.length; i++) {
            if (functionReadsErrorOnParam(callback, i)) return true
          }
        }
        if (prop === 'at' || prop === 'slice' || ELEMENT_HANDLING_METHODS.has(prop)) {
          cur = call
          continue
        }
      }
      cur = parent
      continue
    }
    if (ts.isElementAccessExpression(parent) && parent.expression === cur) {
      cur = parent
      continue
    }
    if (ts.isArrayLiteralExpression(parent) && parent.elements.includes(cur as ts.Expression)) {
      const access = parent.parent
      if (ts.isPropertyAccessExpression(access) && access.expression === parent) {
        const call = access.parent
        if (
          ts.isCallExpression(call) &&
          call.expression === access &&
          ELEMENT_HANDLING_METHODS.has(access.name.text)
        ) {
          const cb = call.arguments[0]
          if (cb && (ts.isArrowFunction(cb) || ts.isFunctionExpression(cb))) {
            for (let i = 0; i < cb.parameters.length; i++) {
              if (functionReadsErrorOnParam(cb, i)) return true
            }
          }
          if (cb && ts.isIdentifier(cb)) {
            const local = findLocalFunction(ref.getSourceFile(), cb.text)
            if (local && functionReadsErrorOnParam(local, 0)) return true
          }
        }
      }
      break
    }
    break
  }
  return false
}

function variableReadsError(
  declName: string,
  declNode: ts.Node,
  sourceFile: ts.SourceFile,
  visited: Set<string>,
): boolean {
  const key = `${declName}@${declNode.pos}`
  if (visited.has(key)) return false
  visited.add(key)
  const scope = enclosingScope(declNode)
  const fromPos = declNode.getEnd()
  return identifierUsedIn(scope, declName, fromPos, (ref) => {
    const p = ref.parent
    if (
      ts.isPropertyAccessExpression(p) &&
      p.expression === ref &&
      (p.name.text === 'error' || p.name.text === 'response')
    ) {
      return true
    }
    if (
      ts.isCallExpression(p) &&
      ts.isIdentifier(p.expression) &&
      p.expression.text === 'throwOnError' &&
      p.arguments.includes(ref)
    ) {
      return true
    }
    if (
      ts.isVariableDeclaration(p) &&
      p.initializer === ref &&
      ts.isObjectBindingPattern(p.name) &&
      objectErrorBindingName(p.name) !== null
    ) {
      return true
    }
    // alias: `const alias = ref as ...`
    let up: ts.Node = ref
    while (
      up.parent &&
      (ts.isParenthesizedExpression(up.parent) ||
        ts.isAsExpression(up.parent) ||
        ts.isNonNullExpression(up.parent) ||
        ts.isSatisfiesExpression(up.parent))
    ) {
      up = up.parent
    }
    const holder = up.parent
    if (
      holder &&
      ts.isVariableDeclaration(holder) &&
      holder.initializer === up &&
      ts.isIdentifier(holder.name) &&
      variableReadsError(holder.name.text, holder, sourceFile, visited)
    ) {
      return true
    }
    // a Promise.all element whose destructured binding reads its error
    if (ts.isArrayLiteralExpression(p)) {
      const call = p.parent
      if (ts.isCallExpression(call) && isPromiseAllCall(call) && analyzePromiseAll(call, ref, sourceFile).handled) {
        return true
      }
    }
    // returned from the enclosing function into an error-reading helper
    if (ts.isReturnStatement(p)) {
      const fn = enclosingFunction(p)
      if (fn && analyzeFunctionReturned(fn, sourceFile).handled) return true
    }
    // passed to a helper (local or known) that reads the error of that argument
    if (ts.isCallExpression(p) && p.arguments.includes(ref)) {
      if (callHelperReadsError(p, p.arguments.indexOf(ref), sourceFile)) return true
    }
    // the reference is itself used to derive a `.error` / `.response` read
    // (e.g. `res.error` or `responses.some((r) => r.response.status === 403)`)
    if (referenceReadsError(ref)) return true
    return false
  })
}

function analyzePromiseAll(
  call: ts.CallExpression,
  elementExpr: ts.Expression,
  sourceFile: ts.SourceFile,
): Verdict {
  let node: ts.Expression = call
  while (
    ts.isParenthesizedExpression(node.parent) ||
    ts.isAsExpression(node.parent) ||
    ts.isAwaitExpression(node.parent) ||
    ts.isSatisfiesExpression(node.parent)
  ) {
    node = node.parent
  }
  const parent = node.parent
  if (ts.isVariableDeclaration(parent) && parent.initializer === node) {
    const name = parent.name
    if (ts.isArrayBindingPattern(name)) {
      const holder = elementExpr.parent
      const idx = holder && ts.isArrayLiteralExpression(holder) ? holder.elements.indexOf(elementExpr) : -1
      if (idx < 0 || idx >= name.elements.length) return discarded('promiseall-element-unmapped')
      const binding = name.elements[idx]
      if (!binding || ts.isOmittedExpression(binding) || !ts.isIdentifier(binding.name)) {
        return discarded('promiseall-complex-binding')
      }
      const varName = binding.name.text
      if (variableReadsError(varName, parent, sourceFile, new Set())) {
        return handledBy('promiseall-element-error-read')
      }
      return discarded(`promiseall-element-without-error-read(${varName})`)
    }
    if (ts.isIdentifier(name)) {
      if (variableReadsError(name.text, parent, sourceFile, new Set())) {
        return handledBy('promiseall-var-error-read')
      }
      return discarded(`promiseall-var-without-error-read(${name.text})`)
    }
    return discarded('promiseall-binding')
  }
  if (ts.isReturnStatement(parent)) {
    const fn = enclosingFunction(parent)
    if (!fn) return discarded('returned-from-top')
    return analyzeFunctionReturned(fn, sourceFile)
  }
  if (ts.isExpressionStatement(parent)) return discarded('promiseall-discarded')
  return discarded('promiseall-unrecognized-parent')
}

function analyzeFunctionReturned(fn: FunctionNode, sourceFile: ts.SourceFile): Verdict {
  // Only an arrow/function expression can be passed directly to a helper call.
  if (!ts.isArrowFunction(fn) && !ts.isFunctionExpression(fn)) return discarded('returned-to-caller')
  let p: ts.Node | undefined = fn.parent
  while (p && (ts.isParenthesizedExpression(p) || ts.isAsExpression(p))) p = p.parent
  if (p && ts.isCallExpression(p) && p.arguments.includes(fn)) {
    const name = helperCallName(p)
    if (TRANSPARENT_HELPERS.has(name)) return analyzeExpr(p, sourceFile)
    if (ERROR_READING_HELPERS.has(name)) return handledBy(`helper:${name}`)
    if (name === 'map') return analyzeExpr(p, sourceFile)
    if (callHelperReadsError(p, p.arguments.indexOf(fn), sourceFile)) return handledBy(`local-helper:${name}`)
    return discarded(`returned-into-unrecognized:${name}`)
  }
  return discarded('returned-to-caller')
}

function analyzeArrowBody(arrow: ts.ArrowFunction, sourceFile: ts.SourceFile): Verdict {
  let p: ts.Node | undefined = arrow.parent
  while (p && (ts.isParenthesizedExpression(p) || ts.isAsExpression(p))) p = p.parent
  if (p && ts.isCallExpression(p) && p.arguments.includes(arrow)) {
    const name = helperCallName(p)
    if (TRANSPARENT_HELPERS.has(name)) return analyzeExpr(p, sourceFile)
    if (ERROR_READING_HELPERS.has(name)) return handledBy(`helper:${name}`)
    if (name === 'map') return analyzeExpr(p, sourceFile)
    if (callHelperReadsError(p, p.arguments.indexOf(arrow), sourceFile)) return handledBy(`local-helper:${name}`)
    return discarded(`arrow-result-passed-to:${name}`)
  }
  return analyzeFunctionReturned(arrow, sourceFile)
}

function analyzeExpr(node: ts.Expression, sourceFile: ts.SourceFile): Verdict {
  const parent: ts.Node | undefined = node.parent
  if (!parent) return discarded('no-parent')

  // Value-preserving syntax: parentheses, casts, awaits.
  if (ts.isParenthesizedExpression(parent) && parent.expression === node) return analyzeExpr(parent, sourceFile)
  if (
    (ts.isAsExpression(parent) ||
      ts.isTypeAssertionExpression(parent) ||
      ts.isSatisfiesExpression(parent) ||
      ts.isNonNullExpression(parent)) &&
    parent.expression === node
  ) {
    return analyzeExpr(parent, sourceFile)
  }
  if (ts.isAwaitExpression(parent) && parent.expression === node) return analyzeExpr(parent, sourceFile)

  // `.then` / `.catch` / `.finally`, or a direct `.error` / `.response` read.
  if (ts.isPropertyAccessExpression(parent) && parent.expression === node) {
    const prop = parent.name.text
    if (prop === 'then' || prop === 'catch' || prop === 'finally') {
      const call = parent.parent
      if (ts.isCallExpression(call) && call.expression === parent) {
        if (prop === 'then') {
          const cb = call.arguments[0]
          if (cb && (ts.isArrowFunction(cb) || ts.isFunctionExpression(cb)) && callbackReadsError(cb)) {
            return handledBy('then-reads-error')
          }
          return discarded('then-drops-error')
        }
        return analyzeExpr(call, sourceFile)
      }
    }
    if (prop === 'error' || prop === 'response') return handledBy('direct-error-read')
    return discarded(`property-access:${prop}`)
  }

  // Concise arrow body: `() => api.GET(...)`.
  if (ts.isArrowFunction(parent) && parent.body === node) return analyzeArrowBody(parent, sourceFile)

  // Argument of a call: throwOnError, an error-reading helper, withTimeout, or Promise.all.
  if (ts.isCallExpression(parent) && parent.arguments.includes(node)) {
    if (isPromiseAllCall(parent)) return analyzePromiseAll(parent, node, sourceFile)
    const idx = parent.arguments.indexOf(node)
    const name = helperCallName(parent)
    if (ts.isIdentifier(parent.expression)) {
      if (name === 'throwOnError') return handledBy('throwOnError')
      if (ERROR_READING_HELPERS.has(name)) return handledBy(`helper:${name}`)
      if (TRANSPARENT_HELPERS.has(name)) return analyzeExpr(parent, sourceFile)
      if (callHelperReadsError(parent, idx, sourceFile)) return handledBy(`local-helper:${name}`)
      return discarded(`argument-to:${name}`)
    }
    if (ts.isPropertyAccessExpression(parent.expression)) {
      if (name === 'map') return analyzeExpr(parent, sourceFile)
      if (name === 'catch' || name === 'finally') return analyzeExpr(parent, sourceFile)
      if (callHelperReadsError(parent, idx, sourceFile)) return handledBy(`local-helper:${name}`)
      return discarded(`argument-to-method:${name}`)
    }
    return discarded('argument-to-expr')
  }

  // Array literal element (e.g. the argument of Promise.all).
  if (ts.isArrayLiteralExpression(parent)) {
    const holder = parent.parent
    if (ts.isCallExpression(holder) && isPromiseAllCall(holder)) {
      return analyzePromiseAll(holder, node, sourceFile)
    }
    return discarded('array-literal-unconsumed')
  }

  // Variable declaration / destructuring.
  if (ts.isVariableDeclaration(parent) && parent.initializer === node) {
    const name = parent.name
    if (ts.isObjectBindingPattern(name)) {
      if (objectErrorBindingName(name) !== null) {
        if (destructuredErrorUsed(name, parent)) return handledBy('destructured-error-used')
        return discarded('destructured-error-unused')
      }
      return discarded('destructured-without-error')
    }
    if (ts.isIdentifier(name)) {
      if (variableReadsError(name.text, parent, sourceFile, new Set())) return handledBy('var-error-read')
      return discarded(`var-without-error-read(${name.text})`)
    }
    return discarded('complex-binding')
  }

  // Reassignment: `resp = await api.POST(...)`.
  if (
    ts.isBinaryExpression(parent) &&
    parent.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
    parent.right === node
  ) {
    if (ts.isIdentifier(parent.left)) {
      if (variableReadsError(parent.left.text, parent, sourceFile, new Set())) return handledBy('assign-error-read')
      return discarded(`assign-without-error-read(${parent.left.text})`)
    }
    return discarded('property-assign')
  }

  // Object literal property: `outcome = { ok: true, res: await api.GET(...) }`.
  if (ts.isPropertyAssignment(parent) && parent.initializer === node) {
    const obj = parent.parent
    if (obj && ts.isObjectLiteralExpression(obj)) {
      const objParent = obj.parent
      if (ts.isVariableDeclaration(objParent) && objParent.initializer === obj && ts.isIdentifier(objParent.name)) {
        if (variableReadsError(objParent.name.text, objParent, sourceFile, new Set())) {
          return handledBy('object-var-error-read')
        }
        return discarded(`object-var-without-error-read(${objParent.name.text})`)
      }
      if (ts.isBinaryExpression(objParent) && objParent.right === obj && ts.isIdentifier(objParent.left)) {
        if (variableReadsError(objParent.left.text, objParent, sourceFile, new Set())) {
          return handledBy('object-assign-error-read')
        }
        return discarded(`object-assign-without-error-read(${objParent.left.text})`)
      }
      if (ts.isReturnStatement(objParent)) return discarded('object-returned')
    }
    return discarded('object-property')
  }

  // Returned from a function: handled only when the caller path is known.
  if (ts.isReturnStatement(parent)) {
    const fn = enclosingFunction(parent)
    if (!fn) return discarded('returned-from-top')
    return analyzeFunctionReturned(fn, sourceFile)
  }

  // Result discarded outright: `await withTimeout(() => api.PUT(...))`.
  if (ts.isExpressionStatement(parent)) return discarded('result-discarded')

  return discarded(`unrecognized-parent:${ts.SyntaxKind[parent.kind]}`)
}

function walkSourceFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isDirectory()) {
      if (!EXCLUDED_DIRS.has(entry.name)) walkSourceFiles(full, acc)
    } else if (
      entry.isFile() &&
      ['.ts', '.vue', '.js'].includes(extname(entry.name)) &&
      !/\.(spec|test)\./.test(entry.name)
    ) {
      acc.push(full)
    }
  }
  return acc
}

/** Scan one file's source. Exported for the positive/negative controls below. */
export function scanSource(source: string, filename: string): ScanResult {
  let blocks
  try {
    blocks = extractScriptBlocks(source, filename)
  } catch {
    // A file that cannot be parsed is not silently skipped: report it.
    return { total: 0, violations: [{ file: filename, line: 0, method: '', reason: 'unparseable-source' }] }
  }
  let total = 0
  const violations: SwallowedApiCall[] = []
  for (const block of blocks) {
    const sourceFile = ts.createSourceFile(
      filename,
      block.content,
      ts.ScriptTarget.Latest,
      /* setParentNodes */ true,
      ts.ScriptKind.TS,
    )
    const calls: ts.CallExpression[] = []
    const findCalls = (node: ts.Node): void => {
      if (isApiCall(node)) calls.push(node)
      ts.forEachChild(node, findCalls)
    }
    findCalls(sourceFile)
    for (const call of calls) {
      total += 1
      const verdict = analyzeExpr(call, sourceFile)
      if (verdict.handled) continue
      const line = sourceFile.getLineAndCharacterOfPosition(call.getStart(sourceFile)).line + 1 + block.lineOffset
      const method = ts.isPropertyAccessExpression(call.expression) ? call.expression.name.text : ''
      violations.push({ file: filename, line, method, reason: verdict.reason })
    }
  }
  return { total, violations }
}

/**
 * Files that legitimately carry an intentional best-effort `api.*` result
 * whose error is not surfaced through the standard channels. Each entry pins
 * the exact number of such sites in the file: any new swallow in the file, or
 * a change in the documented count, fails this spec.
 */
const ALLOWLIST: ReadonlyArray<{ file: string; count: number; reason: string }> = [
  {
    file: 'src/App.vue',
    count: 1,
    reason: 'Error-tracker user context: a failed /api/v1/auth/me read only leaves the tracker without user context (best-effort, documented in-code).',
  },
  {
    file: 'src/composables/useSourceForgeConnection.ts',
    count: 2,
    reason: 'submitNewConnector returns the openapi-fetch result; every caller branches on outcome.error/response (callers check).',
  },
  {
    file: 'src/lib/api/pipelines.ts',
    count: 1,
    reason: 'createBlankPipeline returns the full openapi-fetch result so callers branch on error.code (e.g. pipeline_name_conflict); callers check.',
  },
  {
    file: 'src/lib/api/workspaces.ts',
    count: 1,
    reason: 'loadAllWorkspaces returns null on a failed page so resolveDefaultWorkspaceId throws workspaces_load_failed (fails loudly, tested).',
  },
  {
    file: 'src/views/AcceptInviteView.vue',
    count: 1,
    reason: 'Invite validation is best-effort: a non-2xx leaves data undefined and the view treats it as inconclusive, falling through to the password form.',
  },
  {
    file: 'src/views/AdminNotificationDeliveryLogView.vue',
    count: 1,
    reason: 'Endpoints presence probe fails open to the unknown state (never accuses the operator of having none); documented in-code.',
  },
  {
    file: 'src/views/CheckEditorView.vue',
    count: 1,
    reason: 'Optional check lookup for preselect: a failed read yields no check to preselect (return null), documented in-code.',
  },
  {
    file: 'src/views/CopyPipelineWizard.vue',
    count: 1,
    reason: 'Clone POST checks `if (!data)` and throws a localised failed_to_copy_pipeline error into the wizard error state.',
  },
  {
    file: 'src/views/RunDetailView.vue',
    count: 4,
    reason: 'Optional-fallback blocks (rerun idempotency + node-timeout overrides): best-effort reads fall back to conservative defaults with a console.warn.',
  },
  {
    file: 'src/views/SettingsEmailView.vue',
    count: 1,
    reason: 'Test-email POST checks `if (!result)` and shows the localised test_failed_default error message.',
  },
]

let fullScanCache: { total: number; violations: SwallowedApiCall[] } | null = null

function fullScan(): { total: number; violations: SwallowedApiCall[] } {
  if (fullScanCache) return fullScanCache
  let total = 0
  const violations: SwallowedApiCall[] = []
  for (const path of walkSourceFiles(SRC_DIR)) {
    const relPath = relative(SRC_DIR, path).split(sep).join('/')
    if (EXCLUDED_FILES.has(relPath)) continue
    const result = scanSource(readFileSync(path, 'utf-8'), relPath)
    total += result.total
    violations.push(...result.violations.map((violation) => ({ ...violation, file: `src/${relPath}` })))
  }
  fullScanCache = { total, violations }
  return fullScanCache
}

function collectViolations(): SwallowedApiCall[] {
  return fullScan().violations
}

function allowlistEntry(file: string): { file: string; count: number; reason: string } | undefined {
  return ALLOWLIST.find((entry) => entry.file === file)
}

describe('api results must not swallow openapi-fetch errors (FAR-3797)', () => {
  it('finds the api.* call sites it is meant to police', () => {
    // A broken walk/matcher would make every assertion below pass vacuously.
    expect(fullScan().total).toBeGreaterThan(400)
  }, 30000)

  it('flags a destructured read that drops the error inside a try/catch', () => {
    const { violations } = scanSource(
      `export async function load() {
        try {
          const { data } = await api.GET('/api/v1/things')
          return data
        } catch {
          return null
        }
      }`,
      'synthetic.ts',
    )
    expect(violations).toHaveLength(1)
    expect(violations[0].line).toBe(3)
    expect(violations[0].method).toBe('GET')
    expect(violations[0].reason).toContain('destructured-without-error')
  })

  it('flags a result variable whose error is never read', () => {
    const { violations } = scanSource(
      `export async function save() {
        const res = await api.POST('/api/v1/things', { body: {} })
        return res.data
      }`,
      'synthetic.ts',
    )
    expect(violations).toHaveLength(1)
    expect(violations[0].reason).toContain('var-without-error-read')
  })

  it('flags a result whose error is not read even when the statement mentions an unrelated .error', () => {
    const { violations } = scanSource(
      `export async function submit() {
        const res = await api.POST('/api/v1/things', { body: {} })
        if (!res.data) return form.error
        return res.data
      }`,
      'synthetic.ts',
    )
    expect(violations).toHaveLength(1)
    expect(violations[0].reason).toBe('var-without-error-read(res)')

    const unrelatedResponse = scanSource(
      `export async function submit() {
        const res = await api.POST('/api/v1/things', { body: {} })
        if (!res.data) return other.response
        return res.data
      }`,
      'synthetic.ts',
    )
    expect(unrelatedResponse.violations).toHaveLength(1)
    expect(unrelatedResponse.violations[0].reason).toBe('var-without-error-read(res)')

    const nestedPayloadError = scanSource(
      `export async function submit() {
        const res = await api.POST('/api/v1/things', { body: {} })
        if (res.data?.some((row) => row.error)) return null
        return res.data
      }`,
      'synthetic.ts',
    )
    expect(nestedPayloadError.violations).toHaveLength(1)
    expect(nestedPayloadError.violations[0].reason).toBe('var-without-error-read(res)')
  })

  it('accepts an error read through an array callback over the result variable', () => {
    const { violations } = scanSource(
      `export async function collect() {
        const responses = await Promise.all([api.GET('/api/v1/a'), api.GET('/api/v1/b')])
        if (responses.some((r) => r.response?.status === 403)) return 'forbidden'
        return responses.map((r) => r.data)
      }`,
      'synthetic.ts',
    )
    expect(violations).toEqual([])
  })

  it('flags a discarded result and a .then that drops the error', () => {
    const discarded = scanSource(
      `export async function remove() {
        try {
          await withTimeout((signal) => api.DELETE('/api/v1/things/{id}', { params: { path: { id: '1' } }, signal }))
        } catch (e) {
          console.warn(e)
        }
      }`,
      'synthetic.ts',
    )
    expect(discarded.violations).toHaveLength(1)
    expect(discarded.violations[0].reason).toBe('result-discarded')

    const thenDrops = scanSource(
      `export function list() {
        return api.GET('/api/v1/things').then((r) => r.data?.items ?? [])
      }`,
      'synthetic.ts',
    )
    expect(thenDrops.violations).toHaveLength(1)
    expect(thenDrops.violations[0].reason).toBe('then-drops-error')
  })

  it('flags a destructured error that is never used', () => {
    const { violations } = scanSource(
      `export async function load() {
        const { data, error } = await api.GET('/api/v1/things')
        return data
      }`,
      'synthetic.ts',
    )
    expect(violations).toHaveLength(1)
    expect(violations[0].reason).toBe('destructured-error-unused')
  })

  it('accepts throwOnError, an explicit error branch and error-reading helpers', () => {
    const accepted = [
      `export async function a() {
        return throwOnError(await api.POST('/api/v1/things', { body: {} }))
      }`,
      `export async function b() {
        const { data, error: err } = await api.GET('/api/v1/things')
        if (err) throw err
        return data
      }`,
      `export async function c() {
        const res = await api.GET('/api/v1/things')
        if (res.error) return null
        return res.data
      }`,
      `export async function d() {
        const res = await withTimeout((signal) => api.GET('/api/v1/things', { signal }))
        if (res.response?.status === 404) return null
        return res.data
      }`,
      `export function e() {
        return useDataFetch(() => api.GET('/api/v1/things'))
      }`,
      `export function f() {
        return useDataFetch(async () => {
          const res = await api.GET('/api/v1/things')
          return res
        })
      }`,
      `export function g() {
        return useDataFetch(async () => {
          const res = await api.GET('/api/v1/things')
          return { data: res.data, error: res.error }
        })
      }`,
      `export async function h() {
        const [a, b] = await Promise.all([api.GET('/api/v1/a'), api.GET('/api/v1/b')])
        if (a.error) throw a.error
        if (b.error) throw b.error
        return [a.data, b.data]
      }`,
      `export async function i() {
        const responses = await Promise.all([api.GET('/api/v1/a'), api.GET('/api/v1/b')])
        const failed = responses.find((r) => r.error)
        if (failed) throw failed.error
        return responses
      }`,
      `export async function j() {
        const res = await api.GET('/api/v1/things').then((r) => {
          if (r.error) throw r.error
          return r.data
        })
        return res
      }`,
      `function unwrap(res: { data?: string; error?: unknown }): string | undefined {
        if (res.error) throw res.error
        return res.data
      }
      export async function k() {
        return unwrap(await api.GET('/api/v1/things'))
      }`,
      `export async function l() {
        return runRequest(() => api.GET('/api/v1/things'))
      }`,
      `export async function m() {
        const res = await api.POST('/api/v1/things', { body: {} }).catch(() => ({ data: undefined, error: new Error('failed') }))
        if (res.error) throw res.error
        return res.data
      }`,
    ]
    for (const source of accepted) {
      expect(scanSource(source, 'synthetic.ts').violations, source).toEqual([])
    }
  })

  it('ignores commented-out calls and calls inside strings or template literals', () => {
    const { total, violations } = scanSource(
      `// api.GET('/api/v1/commented')
      /* api.POST('/api/v1/block-comment') */
      export const text = "api.GET('/api/v1/in-string')"
      export const tpl = \`api.DELETE('/api/v1/in-template')\`
      `,
      'synthetic.ts',
    )
    expect(total).toBe(0)
    expect(violations).toEqual([])
  })

  it('scans .vue script blocks only (template text cannot break or fake the parse)', () => {
    const { total, violations } = scanSource(
      `<template>
        <p>Don't show api.GET('/api/v1/fake') here</p>
      </template>
      <script setup lang="ts">
      const { data } = await api.GET('/api/v1/things')
      </script>`,
      'Synthetic.vue',
    )
    expect(total).toBe(1)
    expect(violations).toHaveLength(1)
    expect(violations[0].reason).toBe('destructured-without-error')
  })

  it('no unallowlisted api call site swallows an openapi-fetch error', () => {
    const violations = collectViolations()
    const offending: string[] = []
    const byFile = new Map<string, SwallowedApiCall[]>()
    for (const violation of violations) {
      const list = byFile.get(violation.file) ?? []
      list.push(violation)
      byFile.set(violation.file, list)
    }
    for (const [file, list] of byFile) {
      const entry = allowlistEntry(file)
      if (!entry || list.length > entry.count) {
        for (const v of list) offending.push(`${v.file}:${v.line} [${v.method}] ${v.reason}`)
      }
    }
    expect(offending).toEqual([])
  }, 30000)

  it('every allowlist entry is justified and matches the documented site count', () => {
    const violations = collectViolations()
    const stale: string[] = []
    for (const entry of ALLOWLIST) {
      if (entry.reason.trim().length < 20) stale.push(`${entry.file} (reason missing)`)
      const count = violations.filter((v) => v.file === entry.file).length
      if (count === 0) stale.push(`${entry.file} (no swallowed result any more)`)
      else if (count !== entry.count) stale.push(`${entry.file} (expected ${entry.count} site(s), found ${count})`)
    }
    expect(stale).toEqual([])
  }, 30000)
})
