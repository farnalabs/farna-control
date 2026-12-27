function trimHyphens(value: string): string {
  let start = 0
  let end = value.length
  while (start < end && value[start] === '-') start += 1
  while (end > start && value[end - 1] === '-') end -= 1
  return value.slice(start, end)
}

export function slugify(value: string): string {
  const hyphenated = trimHyphens(
    value.trim().toLowerCase().replace(/[^a-z0-9]+/g, '-'),
  )
  return trimHyphens(hyphenated.slice(0, MAX_SLUG_LENGTH))
}

const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
