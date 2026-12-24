import assert from 'node:assert/strict'
import { test } from 'node:test'
import { fromDrop, fromInput, neighbour, nextSelection, parentOf } from '../src/lib/files.ts'

const items = ['/a', '/b', '/c', '/d'].map((path) => ({ path }))
const pick = (current, anchor, clicked, keys = {}) =>
  [...nextSelection(items, new Set(current), anchor, clicked,
    { toggle: false, range: false, ...keys })].sort()

test('a plain click selects only that item', () => {
  assert.deepEqual(pick(['/a', '/b'], '/a', '/c'), ['/c'])
})
test('ctrl adds and removes', () => {
  assert.deepEqual(pick(['/a'], '/a', '/c', { toggle: true }), ['/a', '/c'])
  assert.deepEqual(pick(['/a', '/c'], '/c', '/c', { toggle: true }), ['/a'])
})
test('shift selects the range in either direction', () => {
  assert.deepEqual(pick(['/b'], '/b', '/d', { range: true }), ['/b', '/c', '/d'])
  assert.deepEqual(pick(['/c'], '/c', '/a', { range: true }), ['/a', '/b', '/c'])
})
test('shift without a usable anchor acts as a plain click', () => {
  assert.deepEqual(pick([], null, '/b', { range: true }), ['/b'])
  assert.deepEqual(pick([], '/gone', '/b', { range: true }), ['/b'])
})
test('parentOf', () => {
  assert.equal(parentOf('/a/b'), '/a')
  assert.equal(parentOf('/a'), '/')
  assert.equal(parentOf('/'), '/')
})
test('neighbour skips what cannot be previewed and stops at the ends', () => {
  const ok = (i) => i.path !== '/b'
  assert.equal(neighbour(items, '/a', 1, ok).path, '/c')
  assert.equal(neighbour(items, '/d', 1, ok), null)
  assert.equal(neighbour(items, '/a', -1, ok), null)
})
test('a folder input keeps its folders', () => {
  const got = fromInput([{ webkitRelativePath: 'trip/day 1/a.jpg' }, { webkitRelativePath: '' }])
  assert.deepEqual(got.map((g) => g.relative), ['trip/day 1', ''])
})
test('a dropped folder is walked past the first batch', async () => {
  const leaf = (name) => ({ name, isFile: true, file: (ok) => ok({ name }) })
  const batches = [[leaf('1'), leaf('2')], [leaf('3')], []]
  const folder = { name: 'trip', isFile: false,
    createReader: () => ({ readEntries: (ok) => ok(batches.shift()) }) }
  const got = await fromDrop([folder, leaf('x')])
  assert.deepEqual(got.map((g) => `${g.relative}|${g.file.name}`),
    ['trip|1', 'trip|2', 'trip|3', '|x'])
})
