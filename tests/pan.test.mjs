import { test } from 'node:test';
import assert from 'node:assert/strict';
import { attachDragPan, attachGlobalDragPan, findScrollableAncestor, isPanExcluded, isOnScrollbar } from '../web/pan.js';

function makeTarget(extra = {}) {
  const handlers = new Map();
  return {
    ...extra,
    addEventListener(type, fn, opts) {
      const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
      handlers.set(`${type}:${capture}`, fn);
    },
    removeEventListener(type, fn, opts) {
      const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
      if (handlers.get(`${type}:${capture}`) === fn) handlers.delete(`${type}:${capture}`);
    },
    fire(type, event) {
      const fn = handlers.get(`${type}:true`) || handlers.get(`${type}:false`);
      if (fn) fn(event);
      return event;
    },
    get handlerCount() { return handlers.size; },
  };
}

function makeNode(tagName, parent, attrs = {}) {
  return {
    nodeType: 1,
    tagName,
    parentNode: parent,
    isContentEditable: !!attrs.contentEditable,
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name); },
  };
}

function setup(options = {}) {
  const classes = new Set();
  const captured = new Set();
  const list = makeTarget({
    nodeType: 1,
    tagName: 'UL',
    parentNode: null,
    scrollTop: 100,
    scrollHeight: 2000,
    clientHeight: 400,
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
    setPointerCapture: (id) => captured.add(id),
    releasePointerCapture: (id) => captured.delete(id),
    hasPointerCapture: (id) => captured.has(id),
    hasAttribute: () => false,
  });
  const doc = makeTarget();
  let clock = 0;
  const frames = [];
  const timers = [];
  const detach = attachDragPan(list, {
    doc,
    now: () => clock,
    raf: (cb) => { frames.push(cb); return frames.length; },
    caf: (id) => { frames[id - 1] = null; },
    setTimeout: (cb, ms) => { timers.push({ cb, ms }); return timers.length; },
    clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].cb = null; },
    ...options,
  });
  const row = makeNode('LI', list);
  const button = makeNode('BUTTON', row);
  return {
    list, doc, classes, captured, frames, timers, detach, row, button,
    tick(ms) { clock += ms; },
    get clock() { return clock; },
  };
}

function ptr(type, fields = {}) {
  const ev = {
    type,
    pointerId: 1,
    pointerType: 'mouse',
    button: 0,
    buttons: type === 'pointerup' ? 0 : 1,
    clientX: 50,
    clientY: 300,
    isTrusted: true,
    cancelable: true,
    prevented: false,
    preventDefault() { this.prevented = true; },
    ...fields,
  };
  return ev;
}

function click(target) {
  return {
    type: 'click', target, prevented: false, stopped: false,
    preventDefault() { this.prevented = true; },
    stopImmediatePropagation() { this.stopped = true; },
  };
}

function drag(s, target, ys, step = 16) {
  const down = s.list.fire('pointerdown', ptr('pointerdown', { target, clientY: ys[0] }));
  const moves = [];
  for (const y of ys.slice(1)) {
    s.tick(step);
    moves.push(s.list.fire('pointermove', ptr('pointermove', { target, clientY: y })));
  }
  s.tick(step);
  const up = s.list.fire('pointerup', ptr('pointerup', { target, clientY: ys[ys.length - 1] }));
  return { down, moves, up };
}

test('tap below threshold is a normal click: no capture, no prevent, click passes', () => {
  const s = setup();
  const { down, moves } = drag(s, s.row, [300, 303, 305]);
  assert.equal(down.prevented, false);
  assert.ok(moves.every((m) => !m.prevented));
  assert.equal(s.captured.size, 0);
  assert.equal(s.list.scrollTop, 100);
  assert.equal(s.classes.size, 0);
  const c = s.doc.fire('click', click(s.row));
  assert.equal(c.prevented, false);
  assert.equal(c.stopped, false);
});

test('drag past threshold pans, captures, and swallows exactly one click', () => {
  const s = setup({ momentum: false });
  const seen = [];
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.button, clientY: 300 }));
  s.tick(16);
  const small = s.list.fire('pointermove', ptr('pointermove', { target: s.button, clientY: 296 }));
  assert.equal(small.prevented, false, 'nothing prevented before threshold');
  assert.equal(s.captured.size, 0, 'no capture before threshold');
  s.tick(16);
  const big = s.list.fire('pointermove', ptr('pointermove', { target: s.button, clientY: 260 }));
  seen.push(s.classes.has('drag-panning'));
  assert.equal(big.prevented, true);
  assert.ok(s.captured.has(1));
  assert.equal(s.list.scrollTop, 140, 'content follows pointer: up 40px scrolls down 40px');
  s.tick(16);
  s.list.fire('pointerup', ptr('pointerup', { target: s.button, clientY: 260 }));
  assert.deepEqual(seen, [true]);
  assert.equal(s.classes.has('drag-panning'), false);
  assert.equal(s.captured.size, 0);

  const first = s.doc.fire('click', click(s.list));
  assert.equal(first.prevented, true);
  assert.equal(first.stopped, true);
  const second = s.doc.fire('click', click(s.button));
  assert.equal(second.prevented, false, 'only one click is suppressed');
});

test('click suppression expires if no click follows the drag', () => {
  const s = setup({ momentum: false });
  drag(s, s.row, [300, 250]);
  const timer = s.timers.at(-1);
  assert.equal(timer.ms, 600);
  timer.cb();
  const c = s.doc.fire('click', click(s.row));
  assert.equal(c.prevented, false);
});

test('a new press disarms a pending suppression', () => {
  const s = setup({ momentum: false });
  drag(s, s.row, [300, 250]);
  drag(s, s.row, [300, 301]); // tap
  const c = s.doc.fire('click', click(s.row));
  assert.equal(c.prevented, false);
});

test('scroll is clamped to the scrollable range', () => {
  const s = setup({ momentum: false });
  drag(s, s.row, [300, 500]);
  assert.equal(s.list.scrollTop, 0);
  s.list.scrollTop = 1500;
  drag(s, s.row, [500, 100]);
  assert.equal(s.list.scrollTop, 1600);
});

test('touch and pen pointers are left entirely native', () => {
  for (const pointerType of ['touch', 'pen']) {
    const s = setup();
    s.list.fire('pointerdown', ptr('pointerdown', { pointerType, target: s.row, clientY: 300 }));
    const m = s.list.fire('pointermove', ptr('pointermove', { pointerType, target: s.row, clientY: 200 }));
    s.list.fire('pointerup', ptr('pointerup', { pointerType, target: s.row, clientY: 200 }));
    assert.equal(m.prevented, false, pointerType);
    assert.equal(s.list.scrollTop, 100, pointerType);
    assert.equal(s.captured.size, 0, pointerType);
    assert.equal(s.doc.fire('click', click(s.row)).prevented, false, pointerType);
  }
});

test('untrusted, non-left and modified presses do not pan', () => {
  const variants = [{ isTrusted: false }, { button: 1 }, { button: 2 }, { ctrlKey: true }, { shiftKey: true }];
  for (const v of variants) {
    const s = setup();
    s.list.fire('pointerdown', ptr('pointerdown', { target: s.row, ...v }));
    const m = s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 200 }));
    assert.equal(m.prevented, false, JSON.stringify(v));
    assert.equal(s.list.scrollTop, 100, JSON.stringify(v));
  }
});

test('form controls, contenteditable and data-no-pan are excluded; buttons are not', () => {
  const s = setup();
  for (const tag of ['INPUT', 'TEXTAREA', 'SELECT']) {
    const el = makeNode(tag, s.row);
    assert.equal(isPanExcluded(el, s.list), true, tag);
    s.list.fire('pointerdown', ptr('pointerdown', { target: el }));
    const m = s.list.fire('pointermove', ptr('pointermove', { target: el, clientY: 200 }));
    assert.equal(m.prevented, false, tag);
    assert.equal(s.list.scrollTop, 100, tag);
  }
  const editable = makeNode('SPAN', makeNode('DIV', s.row, { contentEditable: true }));
  editable.parentNode.isContentEditable = true;
  assert.equal(isPanExcluded(editable, s.list), true);
  const opted = makeNode('SPAN', makeNode('DIV', s.row, { 'data-no-pan': '' }));
  assert.equal(isPanExcluded(opted, s.list), true);
  const label = makeNode('SPAN', s.button);
  assert.equal(isPanExcluded(label, s.list), false, 'nested label inside a button can start a pan');
  assert.equal(isPanExcluded(s.row, s.list), false);
});

test('ancestors above the list are not consulted', () => {
  const outer = makeNode('DIV', null, { 'data-no-pan': '' });
  const list = makeNode('UL', outer);
  const row = makeNode('LI', list);
  assert.equal(isPanExcluded(row, list), false);
});

test('press in the scrollbar gutter is ignored', () => {
  const el = {
    clientWidth: 590, clientHeight: 400, clientLeft: 0, clientTop: 0,
    getBoundingClientRect: () => ({ left: 10, top: 20, width: 600, height: 400 }),
  };
  assert.equal(isOnScrollbar(el, 10 + 595, 100), true);
  assert.equal(isOnScrollbar(el, 10 + 580, 100), false);
  const noBar = { ...el, clientWidth: 600 };
  assert.equal(isOnScrollbar(noBar, 10 + 595, 100), false);

  const s = setup();
  Object.assign(s.list, { clientWidth: 590, getBoundingClientRect: el.getBoundingClientRect });
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.list, clientX: 605, clientY: 300 }));
  const m = s.list.fire('pointermove', ptr('pointermove', { target: s.list, clientX: 605, clientY: 200 }));
  assert.equal(m.prevented, false);
  assert.equal(s.list.scrollTop, 100);
});

test('pointercancel releases the drag without suppressing the next click', () => {
  const s = setup({ momentum: false });
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 250 }));
  assert.ok(s.classes.has('drag-panning'));
  s.list.fire('pointercancel', ptr('pointercancel', { target: s.row }));
  assert.equal(s.classes.has('drag-panning'), false);
  assert.equal(s.captured.size, 0);
  const after = s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 100 }));
  assert.equal(after.prevented, false);
  assert.equal(s.list.scrollTop, 150);
  assert.equal(s.doc.fire('click', click(s.row)).prevented, false);
});

test('lostpointercapture ends the drag', () => {
  const s = setup({ momentum: false });
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 250 }));
  s.captured.clear();
  s.list.fire('lostpointercapture', ptr('lostpointercapture', { target: s.list }));
  assert.equal(s.classes.has('drag-panning'), false);
  const after = s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 100 }));
  assert.equal(after.prevented, false);
});

test('move with no buttons pressed drops a stale press', () => {
  const s = setup();
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  const m = s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 200, buttons: 0 }));
  assert.equal(m.prevented, false);
  assert.equal(s.list.scrollTop, 100);
});

test('other pointer ids are ignored', () => {
  const s = setup();
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  const m = s.list.fire('pointermove', ptr('pointermove', { target: s.row, pointerId: 2, clientY: 200 }));
  assert.equal(m.prevented, false);
  assert.equal(s.list.scrollTop, 100);
});

test('selectstart and dragstart are blocked only while tracking', () => {
  const s = setup({ momentum: false });
  const ev = () => ({ prevented: false, preventDefault() { this.prevented = true; } });
  assert.equal(s.list.fire('selectstart', ev()).prevented, false);
  assert.equal(s.list.fire('dragstart', ev()).prevented, false);
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  assert.equal(s.list.fire('dragstart', ev()).prevented, true, 'no native DnD from a tracked press');
  assert.equal(s.list.fire('selectstart', ev()).prevented, false, 'selection untouched before threshold');
  s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 250 }));
  assert.equal(s.list.fire('selectstart', ev()).prevented, true);
});

test('fast release flings with decaying momentum; new press stops it', () => {
  const s = setup();
  drag(s, s.row, [400, 380, 350, 310], 10); // ~3-4 px/ms upward
  assert.equal(s.list.scrollTop, 190);
  assert.equal(s.frames.length, 1, 'fling scheduled');
  let last = s.list.scrollTop;
  const gains = [];
  for (let i = 0; i < 5; i++) {
    const cb = s.frames.at(-1);
    s.tick(16);
    cb();
    gains.push(s.list.scrollTop - last);
    last = s.list.scrollTop;
  }
  assert.ok(gains.every((g) => g > 0), 'keeps scrolling down');
  assert.ok(gains[4] < gains[0], 'decelerates');
  const pending = s.frames.length;
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  assert.equal(s.frames[pending - 1], null, 'frame cancelled');
});

test('slow release does not fling; wheel stops a fling', () => {
  const s = setup();
  drag(s, s.row, [300, 290, 280, 270], 100);
  assert.equal(s.frames.length, 0);
  drag(s, s.row, [400, 350, 300], 10);
  assert.equal(s.frames.length, 1);
  s.list.fire('wheel', {});
  assert.equal(s.frames[0], null);
});

test('teardown removes listeners and state', () => {
  const s = setup();
  s.list.fire('pointerdown', ptr('pointerdown', { target: s.row }));
  s.list.fire('pointermove', ptr('pointermove', { target: s.row, clientY: 250 }));
  s.detach();
  assert.equal(s.list.handlerCount, 0);
  assert.equal(s.doc.handlerCount, 0);
  assert.equal(s.classes.size, 0);
  assert.equal(s.captured.size, 0);
});

/* ---------- attachGlobalDragPan ---------- */

function el(tagName, parent, { overflowY = 'visible', scrollHeight = 0, clientHeight = 0, attrs = {} } = {}) {
  const classes = new Set();
  const captured = new Set();
  return {
    nodeType: 1,
    tagName,
    parentNode: parent,
    overflowY,
    scrollTop: 0,
    scrollHeight,
    clientHeight,
    classes,
    captured,
    classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) },
    setPointerCapture: (id) => captured.add(id),
    releasePointerCapture: (id) => captured.delete(id),
    hasPointerCapture: (id) => captured.has(id),
    hasAttribute: (name) => Object.prototype.hasOwnProperty.call(attrs, name),
  };
}

function globalSetup() {
  const doc = makeTarget({ nodeType: 9, parentNode: null });
  const body = el('BODY', doc, { overflowY: 'hidden', scrollHeight: 600, clientHeight: 600 });
  // sheet-body scrolls; inside it, a non-overflowing auto list and a hidden wrapper.
  const sheetBody = el('DIV', body, { overflowY: 'auto', scrollHeight: 1500, clientHeight: 400 });
  sheetBody.scrollTop = 50;
  const shortList = el('UL', sheetBody, { overflowY: 'auto', scrollHeight: 200, clientHeight: 200 });
  const row = el('LI', shortList);
  const button = el('BUTTON', row);
  const inner = el('DIV', sheetBody, { overflowY: 'scroll', scrollHeight: 900, clientHeight: 300 });
  const innerRow = el('DIV', inner);
  const plain = el('DIV', body, { overflowY: 'visible', scrollHeight: 2000, clientHeight: 100 });
  const plainChild = el('SPAN', plain);
  let clock = 0;
  const detach = attachGlobalDragPan(doc, {
    doc,
    momentum: false,
    getComputedStyle: (node) => ({ overflowY: node.overflowY }),
    now: () => clock,
    raf: () => 1,
    caf: () => {},
    setTimeout: () => 1,
    clearTimeout: () => {},
  });
  const fire = (type, fields) => doc.fire(type, ptr(type, fields));
  const gdrag = (target, ys) => {
    fire('pointerdown', { target, clientY: ys[0] });
    const moves = ys.slice(1).map((y) => { clock += 16; return fire('pointermove', { target, clientY: y }); });
    clock += 16;
    fire('pointerup', { target, clientY: ys[ys.length - 1] });
    return moves;
  };
  return { doc, body, sheetBody, shortList, row, button, inner, innerRow, plain, plainChild, detach, fire, gdrag };
}

test('findScrollableAncestor picks the nearest overflowing auto/scroll ancestor', () => {
  const g = globalSetup();
  const style = (node) => ({ overflowY: node.overflowY });
  assert.equal(findScrollableAncestor(g.innerRow, g.doc, style), g.inner);
  assert.equal(findScrollableAncestor(g.button, g.doc, style), g.sheetBody, 'non-overflowing list is skipped');
  assert.equal(findScrollableAncestor(g.plainChild, g.doc, style), null, 'overflow visible and hidden body never pan');
  g.detach();
});

test('global pan scrolls the nearest scrollable ancestor only', () => {
  const g = globalSetup();
  g.gdrag(g.innerRow, [300, 260]);
  assert.equal(g.inner.scrollTop, 40);
  assert.equal(g.sheetBody.scrollTop, 50, 'outer scroller untouched');
  assert.equal(g.inner.classes.size, 0, 'class removed after release');
  g.detach();
});

test('global pan skips a non-overflowing ancestor and pans the sheet body', () => {
  const g = globalSetup();
  const moves = g.gdrag(g.row, [300, 250]);
  assert.equal(moves[0].prevented, true);
  assert.equal(g.sheetBody.scrollTop, 100);
  assert.equal(g.shortList.scrollTop, 0);
  g.detach();
});

test('global pan does nothing without a scrollable ancestor', () => {
  const g = globalSetup();
  const moves = g.gdrag(g.plainChild, [300, 200]);
  assert.equal(moves[0].prevented, false);
  assert.equal(g.plain.scrollTop, 0);
  assert.equal(g.body.scrollTop, 0);
  assert.equal(g.doc.fire('click', click(g.plainChild)).prevented, false);
  g.detach();
});

test('global drag from a button in a sheet suppresses exactly one click; taps still click', () => {
  const g = globalSetup();
  g.fire('pointerdown', { target: g.button, clientY: 300 });
  g.fire('pointermove', { target: g.button, clientY: 298 });
  assert.equal(g.sheetBody.captured.size, 0, 'no capture before threshold');
  const m = g.fire('pointermove', { target: g.sheetBody, clientY: 270 });
  assert.equal(m.prevented, true);
  assert.ok(g.sheetBody.captured.has(1));
  assert.ok(g.sheetBody.classes.has('drag-panning'));
  g.fire('pointerup', { target: g.sheetBody, clientY: 270 });
  assert.equal(g.sheetBody.scrollTop, 80);
  assert.equal(g.sheetBody.captured.size, 0);
  assert.equal(g.sheetBody.classes.has('drag-panning'), false);
  assert.equal(g.doc.fire('click', click(g.button)).prevented, true);
  assert.equal(g.doc.fire('click', click(g.button)).prevented, false, 'only one click is suppressed');

  g.gdrag(g.button, [300, 304]);
  assert.equal(g.sheetBody.scrollTop, 80);
  assert.equal(g.doc.fire('click', click(g.button)).prevented, false, 'tap is a click');
  g.detach();
});

test('global pan respects exclusions and the touch/untrusted rules', () => {
  const g = globalSetup();
  const input = el('INPUT', g.sheetBody);
  for (const [target, fields] of [[input, {}], [g.row, { pointerType: 'touch' }], [g.row, { isTrusted: false }], [g.row, { button: 2 }]]) {
    g.fire('pointerdown', { target, clientY: 300, ...fields });
    const m = g.fire('pointermove', { target, clientY: 200, ...fields });
    g.fire('pointerup', { target, clientY: 200, ...fields });
    assert.equal(m.prevented, false);
    assert.equal(g.sheetBody.scrollTop, 50);
  }
  g.detach();
  assert.equal(g.doc.handlerCount, 0);
});
