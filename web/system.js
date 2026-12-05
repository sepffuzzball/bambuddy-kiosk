// System actions (power / app) for the Settings sheet: the catalogue plus the
// pure state machines behind tap-to-confirm and the restart health watch.
// No DOM here, so node:test can drive it with a fake clock.

export const CONFIRM_WINDOW_MS = 4000;
export const HEALTH_INTERVAL_MS = 1000;
export const HEALTH_TIMEOUT_MS = 60000;
export const HEALTH_OK_HOLD_MS = 3000;

export const SYSTEM_ACTIONS = Object.freeze([
  {
    id: 'poweroff', label: 'Shutdown Pi', icon: 'power', danger: true,
    overlay: { title: 'Shutting down...', text: 'It is safe to unplug once the screen goes dark.' },
  },
  {
    id: 'reboot', label: 'Reboot Pi', icon: 'reboot', danger: false,
    overlay: { title: 'Rebooting...', text: 'The kiosk will be back in a minute.' },
  },
  {
    id: 'app-stop', label: 'Shutdown App', icon: 'exit', danger: true,
    overlay: { title: 'Closing kiosk...', text: '' },
  },
  {
    id: 'app-restart', label: 'Restart App', icon: 'restart', danger: false,
    overlay: { title: 'Restarting...', text: 'Waiting for the kiosk to come back.' },
    waitForHealth: true,
  },
].map((a) => Object.freeze({ ...a, overlay: Object.freeze(a.overlay) })));

export const systemAction = (id) => SYSTEM_ACTIONS.find((a) => a.id === id) || null;

/**
 * Two-tap confirmation. The first tap on an action arms it for `windowMs`;
 * a second tap on the same action inside the window returns 'send' and marks
 * the gate busy until done() is called. Taps while busy are ignored.
 */
export function confirmGate({ windowMs = CONFIRM_WINDOW_MS } = {}) {
  let armed = null;
  let armedAt = 0;
  let busy = null;
  return {
    /** @returns {'armed'|'send'|'busy'} */
    tap(id, now) {
      if (busy) return 'busy';
      if (armed === id && now - armedAt <= windowMs) {
        armed = null;
        busy = id;
        return 'send';
      }
      armed = id;
      armedAt = now;
      return 'armed';
    },
    /** Which action is waiting for its second tap at `now`, if any. */
    armedAt(now) {
      if (armed && now - armedAt > windowMs) armed = null;
      return armed;
    },
    /** ms until the armed action lapses (0 when nothing is armed). */
    remaining(now) {
      return armed ? Math.max(0, windowMs - (now - armedAt)) : 0;
    },
    get busy() { return busy; },
    done() { busy = null; },
    reset() { armed = null; busy = null; },
  };
}

/**
 * Decides when an app restart is over. Feed each /health probe result.
 * Reload once health is ok after at least one failure (the old process went
 * away and a new one answered), or after `okHoldMs` of continuous ok (the
 * restart was quick enough that no probe ever failed). Give up after `timeoutMs`.
 */
export function healthWatch({ start, timeoutMs = HEALTH_TIMEOUT_MS, okHoldMs = HEALTH_OK_HOLD_MS }) {
  let sawFailure = false;
  let okSince = null;
  return {
    /** @returns {'wait'|'reload'|'timeout'} */
    feed(ok, now) {
      if (ok) {
        if (okSince == null) okSince = now;
        if (sawFailure || now - okSince >= okHoldMs) return 'reload';
      } else {
        sawFailure = true;
        okSince = null;
      }
      return now - start >= timeoutMs ? 'timeout' : 'wait';
    },
  };
}
