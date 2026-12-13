import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_SORT, SORT_STORAGE_KEY, parseSort, nextSort, loadSort, saveSort, sortSpools, spoolNumber, compareIds,
} from '../web/invsort.js';

const spools = [
  { id: 12, name: 'PLA Black', loc: 'Bin 10' },
  { id: 3, name: 'petg white', loc: 'Bin 2' },
  { id: 7, name: 'PETG White', loc: null },
  { id: 40, name: 'ABS Grey', loc: 'X1C · AMS A1' },
  { id: 5, name: 'Spool 10', loc: 'Bin 2' },
  { id: 9, name: 'Spool 9', loc: '' },
];
const acc = { title: (s) => s.name, place: (s) => s.loc };
const ids = (list) => list.map((s) => s.id);

function memStorage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return { getItem: (k) => (data.has(k) ? data.get(k) : null), setItem: (k, v) => data.set(k, String(v)), data };
}

test('name ascending: case-insensitive, numeric, tie-break by id', () => {
  // "petg white" (3) and "PETG White" (7) tie -> id order; Spool 9 before Spool 10.
  assert.deepEqual(ids(sortSpools(spools, { key: 'name', dir: 'asc' }, acc)), [40, 3, 7, 12, 9, 5]);
});

test('name descending keeps id tie-break ascending', () => {
  assert.deepEqual(ids(sortSpools(spools, { key: 'name', dir: 'desc' }, acc)), [5, 9, 12, 3, 7, 40]);
});

test('location ascending: numeric text, tie-break by name then id, unplaced last', () => {
  // Bin 2 (petg white #3, Spool 10 #5), Bin 10, X1C; then unplaced PETG White #7, Spool 9 #9.
  assert.deepEqual(ids(sortSpools(spools, { key: 'location', dir: 'asc' }, acc)), [3, 5, 12, 40, 7, 9]);
});

test('location descending still puts unplaced spools last', () => {
  assert.deepEqual(ids(sortSpools(spools, { key: 'location', dir: 'desc' }, acc)), [40, 12, 3, 5, 7, 9]);
});

test('location tie-break by name then id', () => {
  const list = [
    { id: 2, name: 'B', loc: 'Bin 1' }, { id: 9, name: 'a', loc: 'Bin 1' }, { id: 1, name: 'A', loc: 'Bin 1' },
  ];
  assert.deepEqual(ids(sortSpools(list, { key: 'location', dir: 'asc' }, acc)), [1, 9, 2]);
  assert.deepEqual(ids(sortSpools(list, { key: 'location', dir: 'desc' }, acc)), [1, 9, 2]);
});

test('spool # sorts numerically both ways', () => {
  assert.deepEqual(ids(sortSpools(spools, { key: 'id', dir: 'asc' }, acc)), [3, 5, 7, 9, 12, 40]);
  assert.deepEqual(ids(sortSpools(spools, { key: 'id', dir: 'desc' }, acc)), [40, 12, 9, 7, 5, 3]);
  assert.ok(compareIds('10', 9) > 0);
  assert.ok(compareIds(2, 'abc') < 0);
});

test('sortSpools does not mutate its input', () => {
  const copy = spools.map((s) => s.id);
  sortSpools(spools, { key: 'id', dir: 'desc' }, acc);
  assert.deepEqual(ids(spools), copy);
});

test('nextSort: new key ascending, same key toggles', () => {
  assert.deepEqual(nextSort({ key: 'name', dir: 'asc' }, 'id'), { key: 'id', dir: 'asc' });
  assert.deepEqual(nextSort({ key: 'id', dir: 'asc' }, 'id'), { key: 'id', dir: 'desc' });
  assert.deepEqual(nextSort({ key: 'id', dir: 'desc' }, 'id'), { key: 'id', dir: 'asc' });
  assert.deepEqual(nextSort({ key: 'id', dir: 'desc' }, 'location'), { key: 'location', dir: 'asc' });
  assert.deepEqual(nextSort({ key: 'id', dir: 'desc' }, 'bogus'), { key: 'id', dir: 'desc' });
});

test('parseSort falls back to Name ascending on invalid values', () => {
  for (const bad of [null, undefined, '', 'name', '{', '[]', '42', '{"key":"color","dir":"asc"}', '{"key":"id","dir":"up"}', { key: 'id' }]) {
    assert.deepEqual(parseSort(bad), DEFAULT_SORT, `input ${JSON.stringify(bad)}`);
  }
  assert.deepEqual(parseSort('{"key":"location","dir":"desc","x":1}'), { key: 'location', dir: 'desc' });
});

test('load/save round-trip through storage; invalid stored value ignored', () => {
  const store = memStorage();
  assert.deepEqual(loadSort(store), DEFAULT_SORT);
  saveSort({ key: 'id', dir: 'desc' }, store);
  assert.equal(store.data.get(SORT_STORAGE_KEY), '{"key":"id","dir":"desc"}');
  assert.deepEqual(loadSort(store), { key: 'id', dir: 'desc' });
  assert.deepEqual(loadSort(memStorage({ [SORT_STORAGE_KEY]: 'garbage' })), DEFAULT_SORT);
  const throwing = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); } };
  assert.deepEqual(loadSort(throwing), DEFAULT_SORT);
  assert.doesNotThrow(() => saveSort({ key: 'id', dir: 'asc' }, throwing));
});

test('spoolNumber formats label numbers', () => {
  assert.equal(spoolNumber(12), '#12');
  assert.equal(spoolNumber(null), '');
});
