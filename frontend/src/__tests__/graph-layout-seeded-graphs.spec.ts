// FAR-2859: "Arrange graph" put the Demo Governance Pipeline's four cards in
// one row, so the risk -> open_pr edge ran through the Human review card.
//
// These tests check geometry: the seeded graph shapes are laid out with the card
// sizes a browser measures, each edge's path is built the way the canvas builds
// it (PipelineEdge's props fed to Vue Flow's own smooth-step function), and no
// path may enter a card it does not connect.
import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { Position, SmoothStepEdge, getSmoothStepPath } from '@vue-flow/core'
import PipelineEdge from '../components/pipeline/edges/PipelineEdge.vue'
import { layoutNodes, type GraphEdgeInput, type GraphNodeInput } from '../utils/graph-layout'
// Mirrors backend/src/farna/db/seed_demo.py; the backend test
// tests/unit/db/test_seed_demo_graph_fixture.py fails if the two drift.
import seededGraphs from './fixtures/demo-seed-graphs.json'

vi.mock('@vue-flow/core', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@vue-flow/core')>()),
  useVueFlow: () => ({ nodes: { value: [] } }),
}))

/** How far a handle's attachment point sits outside its card, as rendered. */
const HANDLE_OVERHANG = 1

interface Size {
  width: number
  height: number
}

interface Card extends Size {
  id: string
  x: number
  y: number
}

type SizeOf = (nodeType: string) => Size | undefined

/** Card boxes measured in Chromium from the seeded cards. */
const measuredInBrowser: SizeOf = (nodeType) => ({ width: 224, height: nodeType === 'hitl' ? 141 : 91 })

const SIZINGS: Array<[string, SizeOf]> = [
  ['browser-measured cards', measuredInBrowser],
  // Extra badges make a card taller than the ones around it, or shorter.
  ['a short HITL card beside tall agent cards', (type) => ({ width: 224, height: type === 'hitl' ? 91 : 180 })],
  // Before Vue Flow has measured anything the layout uses its own defaults.
  ['unmeasured cards', () => undefined],
]

function arrange(nodes: GraphNodeInput[], edges: GraphEdgeInput[]): Map<string, Card> {
  return new Map(
    layoutNodes(nodes, edges).map((laidOut) => {
      const input = nodes.find((node) => node.id === laidOut.id)!
      const size = { width: input.width ?? 200, height: input.height ?? 100 }
      return [laidOut.id, { id: laidOut.id, ...laidOut.position, ...size }]
    }),
  )
}

/** The polyline the canvas draws for a forward edge between two cards. */
function drawnPath(source: Card, target: Card): Array<[number, number]> {
  const wrapper = mount(PipelineEdge, {
    shallow: true,
    props: {
      id: 'edge',
      sourceX: source.x + source.width + HANDLE_OVERHANG,
      sourceY: source.y + source.height / 2,
      targetX: target.x - HANDLE_OVERHANG,
      targetY: target.y + target.height / 2,
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
    },
  })
  const drawn = wrapper.findComponent(SmoothStepEdge).props()
  const [path] = getSmoothStepPath(drawn as unknown as Parameters<typeof getSmoothStepPath>[0])
  wrapper.unmount()
  return [...path.matchAll(/(-?\d+(?:\.\d+)?)[ ,](-?\d+(?:\.\d+)?)/g)].map((match) => [
    Number(match[1]),
    Number(match[2]),
  ])
}

/** Every segment is axis-aligned (corners aside), so its bounding box is exact. */
function entersCard(path: Array<[number, number]>, card: Card): boolean {
  return path.slice(1).some(([x2, y2], index) => {
    const [x1, y1] = path[index]
    return (
      Math.min(x1, x2) < card.x + card.width &&
      Math.max(x1, x2) > card.x &&
      Math.min(y1, y2) < card.y + card.height &&
      Math.max(y1, y2) > card.y
    )
  })
}

/** `source -> target through card` for every edge that enters an unrelated card. */
function crossings(cards: Map<string, Card>, edges: GraphEdgeInput[], name: (id: string) => string): string[] {
  return edges.flatMap((edge) => {
    const path = drawnPath(cards.get(edge.source)!, cards.get(edge.target)!)
    return [...cards.values()]
      .filter((card) => card.id !== edge.source && card.id !== edge.target && entersCard(path, card))
      .map((card) => `${name(edge.source)} -> ${name(edge.target)} through ${name(card.id)}`)
  })
}

function overlaps(a: Card, b: Card): boolean {
  return a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height
}

function overlappingCards(cards: Map<string, Card>): number {
  const all = [...cards.values()]
  return all.flatMap((a, index) => all.slice(index + 1).filter((b) => overlaps(a, b))).length
}

describe.each(SIZINGS)('Arrange graph on the seeded pipelines with %s', (_sizing, sizeOf) => {
  it.each(Object.entries(seededGraphs))('%s: no edge crosses a card it does not connect', (_name, graph) => {
    const cards = arrange(
      graph.nodes.map((node) => ({ id: node.id, ...sizeOf(node.node_type) })),
      graph.edges,
    )
    const label = (id: string) => graph.nodes.find((node) => node.id === id)!.label

    expect(crossings(cards, graph.edges, label).join('\n')).toBe('')
    expect(overlappingCards(cards)).toBe(0)
  })
})

describe('Arrange graph on other graph shapes', () => {
  const sized = (ids: string[]): GraphNodeInput[] => ids.map((id) => ({ id, width: 224, height: 91 }))
  const edgesOf = (...pairs: string[]): GraphEdgeInput[] =>
    pairs.map((pair) => {
      const [source, target] = pair.split('>')
      return { source, target }
    })
  const positions = (cards: Map<string, Card>) =>
    Object.fromEntries([...cards.values()].map((card) => [card.id, [card.x, card.y]]))

  // None of these has an edge that runs through a card, so the arrangement is
  // exactly the plain layered one.
  it('leaves a branching and joining graph on its two rows', () => {
    const cards = arrange(sized(['a', 'b', 'c', 'd']), edgesOf('a>b', 'a>c', 'b>d', 'c>d'))

    expect(positions(cards)).toEqual({ a: [0, 0], b: [264, 0], c: [264, 151], d: [528, 0] })
  })

  it('leaves a three-way parallel fan-out evenly stacked', () => {
    const cards = arrange(sized(['a', 'b', 'c', 'd', 'e']), edgesOf('a>b', 'a>c', 'a>d', 'b>e', 'c>e', 'd>e'))

    expect(positions(cards)).toEqual({ a: [0, 0], b: [264, 0], c: [264, 151], d: [264, 302], e: [528, 0] })
  })

  it('does not move cards for a loop-back edge, which is routed underneath', () => {
    const cards = arrange(sized(['a', 'b', 'c']), edgesOf('a>b', 'b>c', 'c>a'))

    expect(positions(cards)).toEqual({ a: [0, 0], b: [264, 0], c: [528, 0] })
  })

  it('moves the rest of a column down with a card it moves out of the way', () => {
    const graph = edgesOf('a>b', 'a>c', 'b>d', 'c>d', 'a>d')
    const cards = arrange(sized(['a', 'b', 'c', 'd']), graph)

    expect(crossings(cards, graph, (id) => id).join('\n')).toBe('')
    expect(overlappingCards(cards)).toBe(0)
    expect(cards.get('c')!.y - cards.get('b')!.y).toBe(151)
  })

  it('clears every card an edge skips over', () => {
    const graph = edgesOf('a>b', 'b>c', 'c>d', 'd>e', 'a>e')
    const cards = arrange(sized(['a', 'b', 'c', 'd', 'e']), graph)

    expect(crossings(cards, graph, (id) => id).join('\n')).toBe('')
    expect(overlappingCards(cards)).toBe(0)
  })
})
