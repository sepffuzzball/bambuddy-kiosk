import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  rackCells, planUnits, targetableSlots, unitMatches, unitIdFor, displayPosition, slotLabel, isActiveExternal,
} from '../web/rack.js';

const rackSlot = (slot, extra = {}) => ({ slot, exists: true, name: '', color: null, spoolId: null, ...extra });
const extSlot = (slot, position, extra = {}) => ({ slot, position, exists: false, name: '', color: null, spoolId: null, ...extra });

// Shuffled on purpose: positions must come from slot + 1, never array order.
function rack(slots = [4, 0, 8, 2, 6, 1, 3, 7, 5].map((s) => rackSlot(s, { name: `R${s + 1}` }))) {
  return { id: 32, name: 'Rack', layout: 'rack-3h', slots };
}
function external(slots) {
  return { id: 255, name: 'External', layout: 'external', slots };
}
const ams1 = { id: 0, name: 'AMS 1', slots: [0, 1, 2, 3].map((s) => rackSlot(s)) };

test('rack cells follow slot + 1 and the staggered two-row geometry', () => {
  const cells = rackCells(rack());
  assert.deepEqual(cells.map((c) => c.position), [1, 2, 3, 4, 5, 6, 7, 8, 9]);
  for (const c of cells) {
    assert.equal(c.kind, 'rack');
    assert.equal(c.slot.slot + 1, c.position);
    assert.equal(c.slot.name, `R${c.position}`);
    assert.equal(c.column, c.position);
    assert.equal(c.row, c.position % 2 ? 'bottom' : 'top');
  }
  assert.deepEqual(cells.filter((c) => c.row === 'top').map((c) => c.column), [2, 4, 6, 8]);
  assert.deepEqual(cells.filter((c) => c.row === 'bottom').map((c) => c.column), [1, 3, 5, 7, 9]);
});

test('missing rack slots become placeholders', () => {
  const cells = rackCells(rack([rackSlot(0), rackSlot(5)]));
  assert.deepEqual(cells.filter((c) => c.kind === 'rack').map((c) => c.position), [1, 6]);
  assert.equal(cells.filter((c) => c.kind === 'missing').length, 7);
  assert.equal(cells[1].slot, null);
});

test('active external slots replace their rack position, except 2 and 4', () => {
  const ext = external([
    extSlot(3, 1, { exists: true }),
    extSlot(7, 6, { name: 'PETG', color: '#ff0000' }),
    extSlot(1, 9, { spoolId: 42 }),
    extSlot(4, 2, { exists: true, name: 'blocked' }),
    extSlot(5, 4, { spoolId: 7 }),
    extSlot(6, 3), // reported but inactive
    extSlot(8, null, { exists: true }), // generic
  ]);
  const cells = rackCells(rack(), ext);
  const byPos = Object.fromEntries(cells.map((c) => [c.position, c]));
  for (const [pos, slot] of [[1, 3], [6, 7], [9, 1]]) {
    assert.equal(byPos[pos].kind, 'external', `pos ${pos}`);
    assert.equal(byPos[pos].ams.id, 255);
    assert.equal(byPos[pos].slot.slot, slot, 'keeps the real upstream slot');
  }
  for (const pos of [2, 3, 4, 5, 7, 8]) {
    assert.equal(byPos[pos].kind, 'rack', `pos ${pos}`);
    assert.equal(byPos[pos].ams.id, 32);
  }
});

test('no bypass is invented without data', () => {
  assert.equal(isActiveExternal(extSlot(0, 1)), false);
  assert.equal(isActiveExternal(extSlot(0, 1, { name: '   ' })), false);
  assert.equal(isActiveExternal(extSlot(0, 1, { exists: true })), true);
  assert.equal(isActiveExternal(extSlot(0, 1, { spoolId: 0 })), true);
  const cells = rackCells(rack(), external([extSlot(0, 1), extSlot(1, 3)]));
  assert.ok(cells.every((c) => c.kind === 'rack'));
});

test('a bypass can fill a position the rack does not report', () => {
  const cells = rackCells(rack([rackSlot(0)]), external([extSlot(2, 5, { exists: true })]));
  assert.equal(cells[4].kind, 'external');
  assert.equal(cells[2].kind, 'missing');
});

test('planUnits folds the external unit into a rack and leaves others alone', () => {
  const ext = external([extSlot(0, 6, { exists: true })]);
  const plan = planUnits([ams1, rack(), ext]);
  assert.deepEqual(plan.map((u) => [u.kind, u.ams.id]), [['unit', 0], ['rack', 32]]);
  assert.equal(plan[1].external, ext);

  const noRack = planUnits([ams1, ext]);
  assert.deepEqual(noRack.map((u) => [u.kind, u.ams.id]), [['unit', 0], ['unit', 255]]);
  assert.deepEqual(planUnits(undefined), []);
});

test('targetable slots skip placeholders and include bypass coordinates', () => {
  const ext = external([extSlot(7, 6, { exists: true }), extSlot(8, 2, { exists: true })]);
  const t = targetableSlots([ams1, rack([rackSlot(0), rackSlot(5)]), ext]);
  assert.deepEqual(t.map((x) => [x.ams.id, x.slot.slot]), [[0, 0], [0, 1], [0, 2], [0, 3], [32, 0], [255, 7]]);
});

test('scans for the rack or the external unit target the rack block', () => {
  const ext = external([]);
  const list = [ams1, rack(), ext];
  const [unit, rackUnit] = planUnits(list);
  assert.equal(unitMatches(rackUnit, 32), true);
  assert.equal(unitMatches(rackUnit, 255), true);
  assert.equal(unitMatches(rackUnit, '255'), true);
  assert.equal(unitMatches(unit, 255), false);
  assert.equal(unitMatches(rackUnit, null), false);
  assert.equal(unitIdFor(list, 255), 32);
  assert.equal(unitIdFor([ams1, ext], 255), 255);
  assert.equal(unitIdFor(list, 0), 0);
});

test('labels and numbers use physical positions', () => {
  const r = rack();
  const ext = external([extSlot(7, 6, { exists: true })]);
  assert.equal(displayPosition(r, r.slots[0], 0), 5); // slot 4 listed first
  assert.equal(slotLabel(r, r.slots[0], 0), 'Rack · slot 5');
  assert.equal(displayPosition(ext, ext.slots[0], 0), 6);
  assert.equal(slotLabel(ext, ext.slots[0], 0), 'External bypass · slot 6');
  assert.equal(slotLabel(ams1, ams1.slots[2], 2), 'AMS 1 · slot 3');
  const generic = external([extSlot(0, null, { exists: true })]);
  assert.equal(slotLabel(generic, generic.slots[0], 0), 'External');
  assert.equal(slotLabel({ id: 255, layout: 'external', slots: [extSlot(0, null)] }, extSlot(0, null), 0), 'External spool');
  const two = external([extSlot(0, null), extSlot(1, null)]);
  assert.equal(slotLabel(two, two.slots[1], 1), 'External · slot 2');
});
