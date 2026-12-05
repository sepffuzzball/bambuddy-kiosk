import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  SYSTEM_ACTIONS, CONFIRM_WINDOW_MS, confirmGate, healthWatch, systemAction,
} from '../web/system.js';

test('system actions: order, ids and overlay copy', () => {
  assert.deepEqual(SYSTEM_ACTIONS.map((a) => a.id), ['poweroff', 'reboot', 'app-stop', 'app-restart']);
  assert.deepEqual(SYSTEM_ACTIONS.map((a) => a.label), ['Shutdown Pi', 'Reboot Pi', 'Shutdown App', 'Restart App']);
  assert.equal(systemAction('poweroff').overlay.title, 'Shutting down...');
  assert.equal(systemAction('poweroff').overlay.text, 'It is safe to unplug once the screen goes dark.');
  assert.equal(systemAction('reboot').overlay.title, 'Rebooting...');
  assert.equal(systemAction('app-stop').overlay.title, 'Closing kiosk...');
  assert.equal(systemAction('app-restart').overlay.title, 'Restarting...');
  assert.equal(systemAction('app-restart').waitForHealth, true);
  assert.ok(SYSTEM_ACTIONS.filter((a) => a.waitForHealth).length === 1);
  assert.equal(systemAction('rm -rf'), null);
});

test('confirm gate: first tap arms, second tap inside the window sends', () => {
  const gate = confirmGate();
  assert.equal(gate.tap('reboot', 1000), 'armed');
  assert.equal(gate.armedAt(1000), 'reboot');
  assert.equal(gate.remaining(2000), CONFIRM_WINDOW_MS - 1000);
  assert.equal(gate.tap('reboot', 1000 + CONFIRM_WINDOW_MS), 'send');
  assert.equal(gate.busy, 'reboot');
  assert.equal(gate.armedAt(1000 + CONFIRM_WINDOW_MS), null);
});

test('confirm gate: the arm lapses after the window', () => {
  const gate = confirmGate();
  gate.tap('poweroff', 0);
  assert.equal(gate.armedAt(CONFIRM_WINDOW_MS + 1), null);
  assert.equal(gate.remaining(CONFIRM_WINDOW_MS + 1), 0);
  assert.equal(gate.tap('poweroff', CONFIRM_WINDOW_MS + 1), 'armed', 'late second tap only re-arms');
  assert.equal(gate.busy, null);
});

test('confirm gate: tapping another action moves the arm instead of sending', () => {
  const gate = confirmGate();
  gate.tap('poweroff', 0);
  assert.equal(gate.tap('reboot', 100), 'armed');
  assert.equal(gate.armedAt(100), 'reboot');
  assert.equal(gate.tap('poweroff', 200), 'armed');
  assert.equal(gate.tap('poweroff', 300), 'send');
});

test('confirm gate: busy blocks double sends until done()', () => {
  const gate = confirmGate();
  gate.tap('app-restart', 0);
  assert.equal(gate.tap('app-restart', 10), 'send');
  assert.equal(gate.tap('app-restart', 20), 'busy');
  assert.equal(gate.tap('app-restart', 30), 'busy');
  assert.equal(gate.tap('poweroff', 40), 'busy');
  gate.done();
  assert.equal(gate.busy, null);
  assert.equal(gate.tap('app-restart', 50), 'armed', 'after an error the user confirms again');
});

test('health watch: reloads once ok after an outage', () => {
  const w = healthWatch({ start: 0 });
  assert.equal(w.feed(true, 0), 'wait');
  assert.equal(w.feed(false, 1000), 'wait');
  assert.equal(w.feed(false, 2000), 'wait');
  assert.equal(w.feed(true, 3000), 'reload');
});

test('health watch: reloads after 3s of continuous ok when no probe failed', () => {
  const w = healthWatch({ start: 0 });
  assert.equal(w.feed(true, 0), 'wait');
  assert.equal(w.feed(true, 1000), 'wait');
  assert.equal(w.feed(true, 2000), 'wait');
  assert.equal(w.feed(true, 3000), 'reload');
});

test('health watch: times out after 60s without a healthy answer', () => {
  const w = healthWatch({ start: 0 });
  let verdict;
  for (let t = 0; t <= 60000; t += 1000) verdict = w.feed(false, t);
  assert.equal(verdict, 'timeout');
  const w2 = healthWatch({ start: 0 });
  assert.equal(w2.feed(false, 59000), 'wait');
});
