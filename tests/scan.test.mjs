import { test } from 'node:test';
import assert from 'node:assert/strict';
import { ScanBuffer, attachScanner, isEditable, normalizeCode, routeScan } from '../web/scan.js';

function feed(buffer, keys, start = 0, gap = 10) {
  let t = start;
  let last;
  for (const k of keys) {
    last = buffer.key(k, t);
    t += gap;
  }
  return last;
}

test('fast burst followed by Enter is a scan', () => {
  const b = new ScanBuffer();
  const r = feed(b, [...'SPOOL-42', 'Enter']);
  assert.deepEqual(r, { type: 'scan', code: 'SPOOL-42' });
});

test('slow human typing followed by Enter is not a scan', () => {
  const b = new ScanBuffer();
  const r = feed(b, [...'hello', 'Enter'], 0, 180);
  assert.equal(r.type, 'enter');
});

test('codes shorter than minLength are rejected', () => {
  const b = new ScanBuffer({ minLength: 4 });
  assert.equal(feed(b, [...'abc', 'Enter']).type, 'enter');
});

test('slow prefix does not pollute the next burst', () => {
  const b = new ScanBuffer();
  feed(b, [...'xy'], 0, 300);
  const r = feed(b, [...'LOC-7', 'Enter'], 2000, 8);
  assert.deepEqual(r, { type: 'scan', code: 'LOC-7' });
});

test('a long pause before Enter cancels the scan', () => {
  const b = new ScanBuffer();
  feed(b, [...'ABCDEF'], 0, 5);
  assert.equal(b.key('Enter', 1000).type, 'enter');
});

test('shift is ignored, Backspace resets', () => {
  const b = new ScanBuffer();
  assert.equal(feed(b, ['Shift', 'A', 'Shift', 'B', 'C', 'D', 'Enter']).code, 'ABCD');
  assert.equal(feed(b, ['A', 'B', 'Backspace', 'C', 'D', 'Enter']).type, 'enter');
});

test('normalizeCode strips control characters and whitespace', () => {
  assert.equal(normalizeCode('  \u0002AB12\u0003 '), 'AB12');
  assert.equal(normalizeCode(null), '');
});

test('isEditable recognises text fields only', () => {
  assert.equal(isEditable({ tagName: 'INPUT', type: 'text' }), true);
  assert.equal(isEditable({ tagName: 'INPUT', type: 'number' }), true);
  assert.equal(isEditable({ tagName: 'INPUT', type: 'color' }), false);
  assert.equal(isEditable({ tagName: 'BUTTON' }), false);
  assert.equal(isEditable({ tagName: 'TEXTAREA', readOnly: true }), false);
  assert.equal(isEditable(null), false);
});

function makeTarget() {
  let listener = null;
  return {
    addEventListener: (type, fn) => { listener = fn; },
    removeEventListener: () => { listener = null; },
    fire(evt) { listener && listener(evt); },
    get attached() { return listener !== null; },
  };
}

function keyEvent(key) {
  return {
    key,
    prevented: false,
    stopped: false,
    preventDefault() { this.prevented = true; },
    stopImmediatePropagation() { this.stopped = true; },
  };
}

test('attachScanner rolls back an input and can undo', () => {
  const target = makeTarget();
  let clock = 0;
  const input = { tagName: 'INPUT', type: 'text', value: 'PLA ', selectionStart: 4, selectionEnd: 4, setSelectionRange(a) { this.selectionStart = a; this.selectionEnd = a; } };
  const scans = [];
  const detach = attachScanner(target, (code, ctx) => scans.push({ code, ctx }), { now: () => clock, getActive: () => input });

  for (const ch of 'SP-1001') {
    target.fire(keyEvent(ch));
    // emulate the browser inserting the character after keydown
    input.value += ch;
    input.selectionStart = input.selectionEnd = input.value.length;
    clock += 6;
  }
  const enter = keyEvent('Enter');
  target.fire(enter);

  assert.equal(scans.length, 1);
  assert.equal(scans[0].code, 'SP-1001');
  assert.equal(enter.prevented, true);
  assert.equal(input.value, 'PLA ', 'typed text before the burst survives');
  scans[0].ctx.undo();
  assert.equal(input.value, 'PLA SP-1001', 'undo restores the burst for unknown codes');
  detach();
  assert.equal(target.attached, false);
});

test('attachScanner leaves ordinary Enter alone', () => {
  const target = makeTarget();
  let clock = 0;
  const scans = [];
  attachScanner(target, (code) => scans.push(code), { now: () => clock, getActive: () => null });
  for (const ch of 'name') {
    target.fire(keyEvent(ch));
    clock += 200;
  }
  const enter = keyEvent('Enter');
  target.fire(enter);
  assert.equal(scans.length, 0);
  assert.equal(enter.prevented, false);
});

test('routeScan: idle mode', () => {
  assert.deepEqual(routeScan({ kind: 'spool', id: 's1' }), { action: 'openSpool', spoolId: 's1' });
  assert.deepEqual(routeScan({ kind: 'printer', id: 'p1' }), { action: 'targetPrinter', printerId: 'p1' });
  assert.deepEqual(routeScan({ kind: 'ams', id: 'a1', printerId: 'p1' }), { action: 'targetAms', printerId: 'p1', amsId: 'a1' });
  assert.deepEqual(routeScan({ kind: 'location', id: 'l1' }), { action: 'targetLocation', locationId: 'l1' });
  assert.deepEqual(routeScan({ kind: 'weird', id: 'x' }), { action: 'unknown' });
  assert.deepEqual(routeScan(null), { action: 'unknown' });
});

test('routeScan: destination mode picks targets', () => {
  assert.deepEqual(routeScan({ kind: 'printer', id: 'p1' }, 'destination'), { action: 'pickPrinter', printerId: 'p1' });
  assert.deepEqual(routeScan({ kind: 'ams', id: 'a2', printerId: 'p1', amsId: 'a2' }, 'destination'), { action: 'pickAms', printerId: 'p1', amsId: 'a2' });
  assert.deepEqual(routeScan({ kind: 'location', id: 'l1' }, 'destination'), { action: 'placeAt', locationId: 'l1' });
  assert.equal(routeScan({ kind: 'spool', id: 's2' }, 'destination', { inWizard: true }).action, 'ignore');
  assert.equal(routeScan({ kind: 'spool', id: 's2' }, 'destination').action, 'openSpool');
});

test('routeScan: selectSpool and wizard modes', () => {
  assert.deepEqual(routeScan({ kind: 'spool', id: 's3' }, 'selectSpool'), { action: 'selectSpool', spoolId: 's3' });
  assert.equal(routeScan({ kind: 'location', id: 'l1' }, 'selectSpool').action, 'targetLocation');
  assert.equal(routeScan({ kind: 'spool', id: 's3' }, 'wizard').action, 'ignore');
});
