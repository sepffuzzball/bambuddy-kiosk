// Keyboard-wedge barcode/QR scanner detection and scan routing.
// Pure logic lives in ScanBuffer / routeScan so it can be tested without a DOM;
// attachScanner wires it to real keydown events.

export const DEFAULTS = Object.freeze({
  minLength: 4, // shortest code accepted as a scan
  maxGap: 50, // max ms between characters inside one burst
  maxEnterGap: 120, // max ms between last character and Enter
});

/** Strip control characters and surrounding whitespace from a scanned code. */
export function normalizeCode(raw) {
  if (typeof raw !== 'string') return '';
  // eslint-disable-next-line no-control-regex
  return raw.replace(/[\u0000-\u001f\u007f]/g, '').trim();
}

const IGNORED_KEYS = new Set([
  'Shift', 'Control', 'Alt', 'Meta', 'AltGraph', 'CapsLock', 'NumLock',
  'Unidentified', 'Dead',
]);

/**
 * Tracks keystroke timing and decides whether an Enter terminates a scanner burst.
 * key(key, time) returns one of:
 *   { type: 'start' }          first character of a potential burst
 *   { type: 'char' }           character appended to the current burst
 *   { type: 'scan', code }     Enter closed a valid burst
 *   { type: 'enter' }          ordinary Enter (not a scan)
 *   { type: 'ignore' }         modifier / non-character key that does not break a burst
 *   { type: 'reset' }          key that cancels any burst (Backspace, arrows...)
 */
export class ScanBuffer {
  constructor(options = {}) {
    this.opts = { ...DEFAULTS, ...options };
    this.reset();
  }

  reset() {
    this.chars = [];
    this.last = -Infinity;
    this.valid = true;
  }

  get length() {
    return this.chars.length;
  }

  key(key, time) {
    const { minLength, maxGap, maxEnterGap } = this.opts;
    if (key === 'Enter') {
      const ok = this.valid && this.chars.length >= minLength && time - this.last <= maxEnterGap;
      const code = ok ? normalizeCode(this.chars.join('')) : '';
      this.reset();
      return ok && code.length >= minLength ? { type: 'scan', code } : { type: 'enter' };
    }
    if (IGNORED_KEYS.has(key)) return { type: 'ignore' };
    if (typeof key !== 'string' || key.length !== 1) {
      this.reset();
      return { type: 'reset' };
    }
    if (this.chars.length === 0 || time - this.last > maxGap) {
      this.reset();
      this.chars.push(key);
      this.last = time;
      return { type: 'start' };
    }
    this.chars.push(key);
    this.last = time;
    return { type: 'char' };
  }
}

/** True for elements that receive typed characters. */
export function isEditable(el) {
  if (!el) return false;
  if (el.isContentEditable) return true;
  const tag = typeof el.tagName === 'string' ? el.tagName.toUpperCase() : '';
  if (tag === 'TEXTAREA') return !el.readOnly && !el.disabled;
  if (tag !== 'INPUT') return false;
  const type = (el.type || 'text').toLowerCase();
  const nonText = ['button', 'submit', 'reset', 'checkbox', 'radio', 'color', 'file', 'image', 'range', 'hidden'];
  return !nonText.includes(type) && !el.readOnly && !el.disabled;
}

function snapshot(el) {
  if (!isEditable(el) || el.isContentEditable) return null;
  let start = null;
  let end = null;
  try {
    start = el.selectionStart;
    end = el.selectionEnd;
  } catch {
    /* number inputs throw on selection access */
  }
  return { el, value: el.value, start, end };
}

function setValue(el, value, caret) {
  el.value = value;
  if (caret != null) {
    try {
      el.setSelectionRange(caret, caret);
    } catch {
      /* not supported for this input type */
    }
  }
  if (typeof el.dispatchEvent === 'function' && typeof Event === 'function') {
    el.dispatchEvent(new Event('input', { bubbles: true }));
  }
}

/**
 * Listen for scanner bursts on `target` (window/document). Ordinary typing is untouched:
 * characters always reach the focused field; only when an Enter completes a burst is the
 * Enter swallowed and the field rolled back to its pre-burst value.
 * onScan(code, { undo }) - undo() puts the scanned text back (use when the code is unknown).
 * Returns a detach function.
 */
export function attachScanner(target, onScan, options = {}) {
  const buffer = new ScanBuffer(options);
  const now = options.now || (() => (typeof performance !== 'undefined' ? performance.now() : Date.now()));
  let snap = null;

  function handler(event) {
    if (event.isComposing || event.ctrlKey || event.altKey || event.metaKey) {
      buffer.reset();
      snap = null;
      return;
    }
    if (event.repeat) {
      buffer.reset();
      snap = null;
      return;
    }
    const focused = options.getActive ? options.getActive() : (typeof document !== 'undefined' ? document.activeElement : event.target);
    const result = buffer.key(event.key, now());
    if (result.type === 'start') {
      snap = snapshot(focused);
      return;
    }
    if (result.type === 'reset' || result.type === 'enter') {
      snap = null;
      return;
    }
    if (result.type !== 'scan') return;

    event.preventDefault();
    if (typeof event.stopImmediatePropagation === 'function') event.stopImmediatePropagation();
    let undo = () => {};
    if (snap && snap.el === focused && isEditable(focused)) {
      const post = { value: focused.value, caret: (() => { try { return focused.selectionStart; } catch { return null; } })() };
      const el = focused;
      setValue(el, snap.value, snap.start);
      undo = () => setValue(el, post.value, post.caret);
    }
    snap = null;
    onScan(result.code, { undo });
  }

  target.addEventListener('keydown', handler, true);
  return () => target.removeEventListener('keydown', handler, true);
}

/**
 * Decide what a resolved scan should do given the UI mode.
 * mode: 'idle'        nothing pending
 *       'wizard'      inside the add-spool wizard before a destination is needed
 *       'destination' a spool is waiting for a destination (inWizard flags wizard origin)
 *       'selectSpool' a destination is waiting for a spool
 */
export function routeScan(result, mode = 'idle', { inWizard = false } = {}) {
  if (!result || typeof result !== 'object') return { action: 'unknown' };
  const { kind, id } = result;
  const printerId = result.printerId ?? null;
  const amsId = result.amsId ?? (kind === 'ams' ? id : null);
  if (id == null || id === '') return { action: 'unknown' };

  if (mode === 'wizard') return { action: 'ignore', reason: 'Finish the current step first' };

  if (mode === 'destination') {
    if (kind === 'printer') return { action: 'pickPrinter', printerId: id };
    if (kind === 'ams') return { action: 'pickAms', printerId, amsId };
    if (kind === 'location') return { action: 'placeAt', locationId: id };
    if (kind === 'spool') {
      return inWizard
        ? { action: 'ignore', reason: 'Scan a printer, AMS or bin for the new spool' }
        : { action: 'openSpool', spoolId: id };
    }
    return { action: 'unknown' };
  }

  if (mode === 'selectSpool' && kind === 'spool') return { action: 'selectSpool', spoolId: id };

  if (kind === 'spool') return { action: 'openSpool', spoolId: id };
  if (kind === 'printer') return { action: 'targetPrinter', printerId: id };
  if (kind === 'ams') return { action: 'targetAms', printerId, amsId };
  if (kind === 'location') return { action: 'targetLocation', locationId: id };
  return { action: 'unknown' };
}
