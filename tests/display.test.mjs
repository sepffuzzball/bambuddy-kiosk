import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  isPrinting, isStarting, idleMsFrom, detectPrintStarts, printFinished, createDisplayController,
  DEFAULT_IDLE_MINUTES, OFF_RETRY_MS,
} from '../web/display.js';

const IDLE = 15 * 60000;
const TICK = 15000;
const flush = () => new Promise((resolve) => setImmediate(resolve));

/** Controller with a fake clock and a recording send(); fail() makes the next sends reject. */
function rig({ idleMs = IDLE, canSleep } = {}) {
  let t = 1000;
  const calls = [];
  let failing = false;
  const ctrl = createDisplayController({
    idleMs,
    now: () => t,
    canSleep,
    send: (state) => {
      calls.push(state);
      return failing ? Promise.reject(new Error('502')) : Promise.resolve({ ok: true, display: state });
    },
  });
  return {
    ctrl,
    calls,
    advance: async (ms) => { t += ms; await flush(); },
    fail: (v = true) => { failing = v; },
  };
}

const P = (id, status, job = '') => ({ id, status, job });

test('status sets: printing includes paused, starting excludes it, case-insensitive', () => {
  for (const s of ['running', 'PRINTING', 'Prepare', 'slicing', 'pause', 'PAUSED']) assert.equal(isPrinting(s), true, s);
  for (const s of ['idle', 'finish', 'failed', 'offline', '', null, undefined]) assert.equal(isPrinting(s), false, String(s));
  assert.equal(isStarting('RUNNING'), true);
  assert.equal(isStarting('paused'), false);
  assert.equal(isStarting('pause'), false);
});

test('idle minutes: default 15, invalid falls back', () => {
  assert.equal(DEFAULT_IDLE_MINUTES, 15);
  assert.equal(idleMsFrom(5), 5 * 60000);
  assert.equal(idleMsFrom(undefined), IDLE);
  assert.equal(idleMsFrom(0), IDLE);
  assert.equal(idleMsFrom('x'), IDLE);
});

test('start detection: entering printing, job change, pause/resume, new printers', () => {
  assert.deepEqual(detectPrintStarts([P(1, 'idle')], [P(1, 'prepare', 'a')]), [1]);
  assert.deepEqual(detectPrintStarts([P(1, 'FINISH', 'a')], [P(1, 'RUNNING', 'a')]), [1]);
  assert.deepEqual(detectPrintStarts([P(1, 'running', 'a')], [P(1, 'running', 'b')]), [1]);
  assert.deepEqual(detectPrintStarts([P(1, 'paused', 'a')], [P(1, 'running', 'a')]), [], 'resume is not a start');
  assert.deepEqual(detectPrintStarts([P(1, 'running', 'a')], [P(1, 'paused', 'a')]), []);
  assert.deepEqual(detectPrintStarts([P(1, 'running', 'a')], [P(1, 'running', 'a')]), []);
  assert.deepEqual(detectPrintStarts([P(1, 'prepare', '')], [P(1, 'running', 'a')]), [], 'job name filling in is not a new start');
  assert.deepEqual(detectPrintStarts([], [P(2, 'running', 'a')]), [], 'new printer already printing');
  assert.deepEqual(detectPrintStarts([P(1, 'idle')], [P(1, 'idle'), P(2, 'printing', 'x')]), []);
  assert.deepEqual(detectPrintStarts([P('1', 'idle'), P(2, 'idle')], [P(1, 'slicing'), P(2, 'printing')]), [1, 2]);
});

test('finish detection', () => {
  assert.equal(printFinished([P(1, 'running')], [P(1, 'finish')]), true);
  assert.equal(printFinished([P(1, 'paused')], [P(1, 'idle')]), true);
  assert.equal(printFinished([P(1, 'running')], []), true, 'printer vanished mid-print');
  assert.equal(printFinished([P(1, 'running')], [P(1, 'paused')]), false);
  assert.equal(printFinished([P(1, 'idle')], [P(1, 'idle')]), false);
});

test('startup: activity sends on once; repeats are not resent', async () => {
  const r = rig();
  r.ctrl.activity();
  await r.advance(0);
  r.ctrl.activity();
  r.ctrl.activity();
  await r.advance(10);
  assert.deepEqual(r.calls, ['on']);
  assert.equal(r.ctrl.state, 'on');
});

test('sleeps after the idle period only when nothing is printing', async () => {
  const r = rig();
  r.ctrl.activity();
  r.ctrl.observe([P(1, 'idle')]);
  await r.advance(IDLE - 1);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on']);
  await r.advance(1);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
  assert.equal(r.ctrl.state, 'off');
  assert.equal(r.ctrl.asleep, true);
  r.ctrl.tick();
  await r.advance(TICK);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off'], 'no duplicate off');
});

test('printing blocks sleep; the finish restarts the idle period', async () => {
  const r = rig();
  r.ctrl.activity();
  r.ctrl.observe([P(1, 'idle')]);
  r.ctrl.observe([P(1, 'running', 'a')]);
  await r.advance(IDLE * 3);
  r.ctrl.observe([P(1, 'paused', 'a')]);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on'], 'paused still counts as printing');
  r.ctrl.observe([P(1, 'finish', 'a')]);
  await r.advance(IDLE - 1);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on'], 'finished state stays visible for the full idle period');
  await r.advance(1);
  r.ctrl.observe([P(1, 'finish', 'a')]);
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off'], 'observe evaluates the idle condition');
});

test('failing /api/state counts as not printing', async () => {
  const r = rig();
  r.ctrl.activity();
  r.ctrl.observe([P(1, 'running', 'a')]);
  await r.advance(IDLE);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on']);
  r.ctrl.observe(null);
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
});

test('canSleep veto (system overlay) blocks sleep', async () => {
  let overlay = true;
  const r = rig({ canSleep: () => !overlay });
  r.ctrl.activity();
  await r.advance(IDLE);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on']);
  overlay = false;
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
});

test('activity and scans wake a sleeping screen and restart the idle period', async () => {
  const r = rig();
  r.ctrl.activity();
  await r.advance(IDLE);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
  r.ctrl.activity(); // touch / key / scan all call activity()
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off', 'on']);
  assert.equal(r.ctrl.asleep, false);
  await r.advance(IDLE - 1);
  r.ctrl.tick();
  await r.advance(0);
  assert.equal(r.calls.length, 3);
});

test('first poll is a baseline; a later start wakes the screen and is reported', async () => {
  const r = rig();
  r.ctrl.activity();
  assert.deepEqual(r.ctrl.observe([P(1, 'running', 'a'), P(2, 'idle')]).starts, [], 'baseline');
  r.ctrl.observe([P(1, 'finish', 'a'), P(2, 'idle')]);
  await r.advance(IDLE);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
  assert.deepEqual(r.ctrl.observe([P(1, 'finish', 'a'), P(2, 'prepare', 'b')]).starts, [2]);
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off', 'on']);
  // print start counts as activity: printing blocks sleep, then the finish restarts the clock
  r.ctrl.observe([P(1, 'finish', 'a'), P(2, 'idle', 'b')]);
  await r.advance(IDLE - 1);
  r.ctrl.tick();
  await r.advance(0);
  assert.equal(r.calls.length, 3);
});

test('a failed poll keeps the baseline: a start during the outage is still detected', () => {
  const r = rig();
  r.ctrl.observe([P(1, 'idle')]);
  r.ctrl.observe(null);
  assert.deepEqual(r.ctrl.observe([P(1, 'running', 'a')]).starts, [1]);
});

test('a failed off is retried no sooner than 60s', async () => {
  const r = rig();
  r.ctrl.activity();
  await r.advance(IDLE);
  r.fail();
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
  assert.equal(r.ctrl.asleep, false, 'screen is still lit after a failed off');
  await r.advance(TICK);
  r.ctrl.tick();
  await r.advance(OFF_RETRY_MS - TICK - 1);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off']);
  r.fail(false);
  await r.advance(1);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'off', 'off']);
  assert.equal(r.ctrl.state, 'off');
});

test('a failed on is retried on the next activity, not by the timer', async () => {
  const r = rig();
  r.fail();
  r.ctrl.activity();
  await r.advance(0);
  r.ctrl.tick();
  await r.advance(TICK);
  r.ctrl.tick();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on']);
  r.fail(false);
  r.ctrl.activity();
  await r.advance(0);
  assert.deepEqual(r.calls, ['on', 'on']);
  assert.equal(r.ctrl.state, 'on');
});

test('one request at a time; a wish made meanwhile is sent after it settles', async () => {
  let t = 0;
  const calls = [];
  const pending = [];
  const ctrl = createDisplayController({
    idleMs: 1000,
    now: () => t,
    send: (s) => { calls.push(s); return new Promise((resolve) => pending.push(resolve)); },
  });
  ctrl.activity();
  pending.shift()();
  await flush();
  t = 1000;
  ctrl.tick();
  assert.deepEqual(calls, ['on', 'off']);
  assert.equal(ctrl.asleep, true, 'asleep while the off is in flight');
  ctrl.activity(); // touch during the slow off call
  ctrl.tick();
  assert.deepEqual(calls, ['on', 'off'], 'nothing sent while a request is in flight');
  pending.shift()();
  await flush();
  assert.deepEqual(calls, ['on', 'off', 'on']);
  pending.shift()();
  await flush();
  assert.equal(ctrl.state, 'on');
});

test('a send that throws synchronously counts as a failure', async () => {
  let t = 0;
  const calls = [];
  const ctrl = createDisplayController({
    idleMs: 1000, now: () => t,
    send: (s) => { calls.push(s); throw new Error('boom'); },
  });
  ctrl.activity();
  await flush();
  ctrl.activity();
  await flush();
  assert.deepEqual(calls, ['on', 'on']);
});
