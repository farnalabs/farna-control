import { describe, it, expect } from 'vitest'
import {
  NODE_NUDGE_STEP,
  arrowAxisDelta,
  filterCanvasCommands,
  isTypingTarget,
  nearestNodeInDirection,
  type CanvasCommand,
  type PositionedCanvasNode,
} from '../views/pipelineEditorCanvasKeyboard'

const commands: CanvasCommand[] = [
  { id: 'add-node', label: 'Add agent node', shortcut: 'A' },
  { id: 'connect', label: 'Connect nodes', shortcut: 'E' },
  { id: 'fit', label: 'Fit view', shortcut: '' },
]

describe('pipelineEditorCanvasKeyboard', () => {
  it('steps a nudged node by twenty pixels', () => {
    expect(NODE_NUDGE_STEP).toBe(20)
  })

  it('classifies editable and non-element event targets', () => {
    expect(isTypingTarget(null)).toBe(false)
    expect(isTypingTarget(document.createTextNode('label'))).toBe(false)
    expect(isTypingTarget(document.createElement('input'))).toBe(true)
    expect(isTypingTarget(document.createElement('textarea'))).toBe(true)
    expect(isTypingTarget(document.createElement('select'))).toBe(true)
    expect(isTypingTarget(document.createElement('div'))).toBe(false)
    const editable = document.createElement('div')
    Object.defineProperty(editable, 'isContentEditable', { value: true })
    expect(isTypingTarget(editable)).toBe(true)
  })

  it('maps an arrow key to a signed axis delta', () => {
    expect(arrowAxisDelta('ArrowRight', 'ArrowRight', 'ArrowLeft')).toBe(1)
    expect(arrowAxisDelta('ArrowLeft', 'ArrowRight', 'ArrowLeft')).toBe(-1)
    expect(arrowAxisDelta('ArrowUp', 'ArrowDown', 'ArrowUp')).toBe(-1)
    expect(arrowAxisDelta('Enter', 'ArrowRight', 'ArrowLeft')).toBe(0)
  })

  describe('nearestNodeInDirection', () => {
    const nodes: PositionedCanvasNode[] = [
      { id: 'a', position: { x: 0, y: 0 } },
      { id: 'b', position: { x: 200, y: 0 } },
      { id: 'c', position: { x: 0, y: 200 } },
      { id: 'd', position: { x: -200, y: 0 } },
      { id: 'no-position' },
    ]

    it('returns null when the source is missing or has no position', () => {
      expect(nearestNodeInDirection(nodes, 'missing', 'ArrowRight')).toBeNull()
      const unpositioned: PositionedCanvasNode[] = [
        { id: 'from' },
        { id: 'b', position: { x: 10, y: 0 } },
      ]
      expect(nearestNodeInDirection(unpositioned, 'from', 'ArrowRight')).toBeNull()
    })

    it('picks the nearest node in each direction and ignores nodes without positions', () => {
      expect(nearestNodeInDirection(nodes, 'a', 'ArrowRight')).toBe('b')
      expect(nearestNodeInDirection(nodes, 'a', 'ArrowLeft')).toBe('d')
      expect(nearestNodeInDirection(nodes, 'a', 'ArrowDown')).toBe('c')
    })

    it('returns null when no node lies ahead along the pressed axis', () => {
      expect(nearestNodeInDirection(nodes, 'a', 'ArrowUp')).toBeNull()
      expect(nearestNodeInDirection(nodes, 'b', 'ArrowRight')).toBeNull()
    })

    it('keeps the closest candidate when a farther node matches too', () => {
      const extended: PositionedCanvasNode[] = [
        ...nodes,
        { id: 'closer', position: { x: 100, y: 0 } },
        { id: 'farther', position: { x: 400, y: 0 } },
      ]
      expect(nearestNodeInDirection(extended, 'a', 'ArrowRight')).toBe('closer')
    })
  })

  describe('filterCanvasCommands', () => {
    it('keeps the full list for a blank query', () => {
      expect(filterCanvasCommands(commands, '')).toBe(commands)
      expect(filterCanvasCommands(commands, '   ')).toBe(commands)
    })

    it('filters by label case-insensitively after trimming', () => {
      expect(filterCanvasCommands(commands, '  FIT ').map((command) => command.id)).toEqual(['fit'])
      expect(filterCanvasCommands(commands, 'NODE').map((command) => command.id)).toEqual([
        'add-node',
        'connect',
      ])
    })

    it('returns an empty list when nothing matches', () => {
      expect(filterCanvasCommands(commands, 'zzz')).toHaveLength(0)
    })
  })
})
