import { describe, it, expect } from 'vitest'
import { safeExternalUrl, safeInternalPath } from '../lib/safeUrl'

describe('safeExternalUrl', () => {
  it.each([
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    ' javascript:alert(1)',
    '\tjavascript:alert(1)',
    ' JaVaScRiPt:alert(1)',
    'java\nscript:alert(1)',
    '//evil.example.com/path',
    'not a url',
    '',
    '   ',
  ])('refuses %s', (value) => {
    expect(safeExternalUrl(value)).toBeNull()
  })

  it.each([
    'https://example.com/keys',
    'http://localhost:3000/trace/abc',
    'HTTPS://example.com/keys',
    '  https://example.com/keys  ',
  ])('allows %s', (value) => {
    expect(safeExternalUrl(value)).toBe(value.trim())
  })

  it('refuses null and undefined', () => {
    expect(safeExternalUrl(null)).toBeNull()
    expect(safeExternalUrl(undefined)).toBeNull()
  })
})

describe('safeInternalPath', () => {
  it.each([
    'https://evil.example.com',
    'javascript:alert(1)',
    '//evil.example.com/path',
    'runs/abc',
    '/runs\\..\\admin',
    '',
  ])('refuses %s', (value) => {
    expect(safeInternalPath(value)).toBeNull()
  })

  it.each(['/runs/abc', '/lifecycle-maps/1?version=2', ' /runs/abc '])(
    'allows %s',
    (value) => {
      expect(safeInternalPath(value)).toBe(value.trim())
    },
  )

  it('refuses null and undefined', () => {
    expect(safeInternalPath(null)).toBeNull()
    expect(safeInternalPath(undefined)).toBeNull()
  })
})
