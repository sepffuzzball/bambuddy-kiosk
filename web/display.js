// Screen sleep / wake policy and print-start detection.
// Pure logic, no DOM: app.js feeds it activity, printer polls and timer ticks,
// and it decides when to ask the backend to switch the physical screen.
// node:test drives it with a fake clock and a fake send().

export const DEFAULT_IDLE_MINUTES = 15;
export const TICK_MS = 15000;
export const OFF_RETRY_MS = 60000;

const PRINTING = new Set(['running', 'printing', 'prepare', 'slicing', 'pause', 'paused']);
const STARTING = new Set(['running', 'printing', 'prepare', 'slicing']);

const norm = (status) => (status == null ? '' : String(status).trim().toLowerCase());
const key = (id) => (id == null ? '' : String(id));
const jobOf = (p) => (p && p.job != null ? String(p.job) : '');

/** True when a printer status counts as an active print (paused included). */
export function isPrinting(status) {
  return PRINTING.has(norm(status));
}

/** True for statuses a print can start into (paused excluded). */
export function isStarting(status) {
  return STARTING.has(norm(status));
}

/** Idle timeout in ms from /api/system's displayIdleMinutes (default 15). */
export function idleMsFrom(minutes) {
  const n = Number(minutes);
  return (Number.isFinite(n) && n > 0 ? n : DEFAULT_IDLE_MINUTES) * 60000;
}

function byId(printers) {
  const map = new Map();
  for (const p of Array.isArray(printers) ? printers : []) {
    if (p && typeof p === 'object' && p.id != null) map.set(key(p.id), p);
  }
  return map;
}

/**
 * Ids of printers whose print started between two polls: the printer moved
 * into running/printing/prepare/slicing from a non-printing status, or its job
 * name changed while printing. Resume from pause is not a start, nor is a
 * printer that first appears already printing (no previous status to compare),
 * nor a job name filling in for a print already reported.
 */
export function detectPrintStarts(prevPrinters, nextPrinters) {
  const prev = byId(prevPrinters);
  const starts = [];
  for (const [id, p] of byId(nextPrinters)) {
    if (!isStarting(p.status)) continue;
    const q = prev.get(id);
    if (!q) continue;
    if (!isPrinting(q.status)) starts.push(p.id);
    else if (jobOf(q) && jobOf(p) && jobOf(q) !== jobOf(p)) starts.push(p.id);
  }
  return starts;
}

/** True when some printer that was printing is no longer printing (or vanished). */
export function printFinished(prevPrinters, nextPrinters) {
  const next = byId(nextPrinters);
  for (const [id, q] of byId(prevPrinters)) {
    if (!isPrinting(q.status)) continue;
    const p = next.get(id);
    if (!p || !isPrinting(p.status)) return true;
  }
  return false;
}

export function anyPrinting(printers) {
  return Array.isArray(printers) && printers.some((p) => p && isPrinting(p.status));
}

/**
 * Screen controller.
 *   idleMs      inactivity before sleeping
 *   now()       monotonic clock (performance.now in the browser)
 *   send(state) Promise; resolves when the backend switched the screen, rejects otherwise
 *   canSleep()  extra veto (e.g. a shutdown overlay is on screen)
 *
 * Rules: never send the state last sent successfully; one request at a time
 * (the latest wish is replayed when it settles); a failed 'off' is retried no
 * sooner than offRetryMs; a failed 'on' is retried by the next activity.
 */
export function createDisplayController({
  idleMs, now, send, canSleep = () => true, offRetryMs = OFF_RETRY_MS,
}) {
  let lastActivity = now();
  let printing = false;
  let baseline = null; // printers from the last successful poll; null until the first
  let lastSent = null; // 'on' | 'off' | null
  let lastFailed = false;
  let failedAt = -Infinity;
  let inFlight = null; // state being sent
  let queued = null; // wish made while a request was in flight
  let screen = 'unknown'; // last state the backend confirmed

  function want(target) {
    if (inFlight) {
      queued = target;
      return;
    }
    if (target === lastSent && !lastFailed) return;
    if (target === 'off' && lastSent === 'off' && lastFailed && now() - failedAt < offRetryMs) return;
    inFlight = target;
    lastSent = target;
    lastFailed = false;
    let ok = false;
    let p;
    try {
      p = Promise.resolve(send(target));
    } catch (err) {
      p = Promise.reject(err);
    }
    p.then(() => { ok = true; }, () => {}).then(() => {
      inFlight = null;
      if (ok) screen = target;
      else {
        lastFailed = true;
        failedAt = now();
      }
      const next = queued;
      queued = null;
      // replay a wish made meanwhile; a failed 'on' waits for the next activity
      if (next && (ok || next !== target)) want(next);
    });
  }

  function idle() {
    return now() - lastActivity >= idleMs;
  }

  function tick() {
    if (!printing && idle() && canSleep()) want('off');
  }

  return {
    /** User touched, typed or scanned: wake and restart the idle period. */
    activity() {
      lastActivity = now();
      want('on');
    },
    /**
     * Feed a poll result: the printer list, or null when /api/state failed
     * (treated as not printing). The first successful poll is only a baseline.
     */
    observe(printers) {
      let starts = [];
      if (printers == null) {
        printing = false;
      } else {
        const list = Array.isArray(printers) ? printers.map((p) => ({ id: p?.id, status: p?.status, job: p?.job })) : [];
        if (baseline) {
          starts = detectPrintStarts(baseline, list);
          if (starts.length || printFinished(baseline, list)) lastActivity = now();
        }
        baseline = list;
        printing = anyPrinting(list);
        if (starts.length) want('on');
      }
      tick();
      return { starts };
    },
    tick,
    /** Screen state the backend last confirmed: 'on' | 'off' | 'unknown'. */
    get state() { return screen; },
    /** True while the screen is (or is being) switched off: a wake gesture must not act. */
    get asleep() { return lastSent === 'off' && !lastFailed; },
    get printing() { return printing; },
    get pending() { return inFlight; },
  };
}
