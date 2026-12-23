import assert from 'node:assert/strict'
import { test } from 'node:test'
import { fixOrder, inputEdges, lastInput } from './inputs.ts'

const edge = (source: string, order?: number, id = `xy-edge__${source}-j`) =>
  ({ id, source, target: 'j', ...(order == null ? {} : { data: { order } }) })
const names = (es: any[]) => inputEdges(es, 'j').map((e) => e.source).join('')

test('inputs are in the order they were connected', () => {
  let es: any[] = []
  for (const s of 'cab') es = [...es, { ...edge(s), data: lastInput(es, 'j') }]
  assert.equal(names(es), 'cab')
  assert.equal(names([...es].sort((a, b) => (a.id < b.id ? -1 : 1))), 'cab', 'whatever order the file has')
})

test('older connections keep their order, and a new one goes last', () => {
  const old = [edge('m'), edge('b')]
  assert.equal(names(old), 'bm')
  assert.equal(names([...old, { ...edge('a'), data: lastInput(old, 'j') }]), 'bma')
})

test('replacing a connection can keep its place', () => {
  const es = fixOrder([edge('b'), edge('m'), edge('z')], 'j')
  const swapped = es.map((e) => (e.source === 'b' ? { ...e, id: 'zzz-new', source: 'stop' } : e))
  assert.deepEqual(inputEdges(swapped, 'j').map((e) => e.source), ['stop', 'm', 'z'])
  assert.equal(fixOrder([edge('b')], 'j')[0].data, undefined, 'one input: nothing to write down')
})
