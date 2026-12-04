// Drag-to-scroll for vertical lists when "touch" arrives as a mouse.
//
// On the Pi kiosk, labwc can deliver touchscreen input as emulated mouse
// events, so overflow lists never get native touch panning. attachDragPan()
// makes a trusted left-button mouse drag pan the element vertically, while
// leaving everything else native:
//   - touch / pen pointers: untouched (native panning, taps, momentum)
//   - wheel and keyboard scrolling: untouched
//   - a press that moves less than `threshold` px is an ordinary click
//   - form controls, [contenteditable], [data-no-pan] and the scrollbar gutter
//     never start a pan; buttons and clickable rows do
// Nothing is captured or prevented until the pointer crosses the threshold.
// After a real drag the click that follows the release is swallowed once.
// While dragging, the element carries the `drag-panning` class so CSS can turn
// off text selection and show a grabbing cursor.

export const DEFAULTS = Object.freeze({
  threshold: 8, // px of vertical travel before a press becomes a pan
  className: 'drag-panning',
  momentum: true,
  minFlingVelocity: 0.25, // px/ms needed to start a fling
  maxFlingVelocity: 4, // px/ms cap
  friction: 0.95, // velocity multiplier per 16ms frame
  stopVelocity: 0.02, // px/ms at which a fling stops
  sampleWindow: 100, // ms of movement history used for release velocity
  clickSuppressMs: 600, // how long a pending click suppression stays armed
  trustedOnly: true, // ignore synthetic (untrusted) events
});

const IGNORE_TAGS = new Set(['INPUT', 'TEXTAREA', 'SELECT', 'OPTION', 'OPTGROUP', 'DATALIST']);

/** True when `target` (or an ancestor up to and including `root`) must never start a pan. */
export function isPanExcluded(target, root) {
  let node = target;
  while (node && node.nodeType !== 9) {
    if (node.nodeType === undefined || node.nodeType === 1) {
      const tag = typeof node.tagName === 'string' ? node.tagName.toUpperCase() : '';
      if (IGNORE_TAGS.has(tag)) return true;
      if (node.isContentEditable === true) return true;
      if (typeof node.hasAttribute === 'function' && node.hasAttribute('data-no-pan')) return true;
    }
    if (node === root) break;
    node = node.parentNode;
  }
  return false;
}

/** True when a press at clientX/clientY lands in the element's scrollbar gutter. */
export function isOnScrollbar(element, clientX, clientY) {
  if (typeof element.getBoundingClientRect !== 'function') return false;
  const rect = element.getBoundingClientRect();
  const left = clientX - rect.left - (element.clientLeft || 0);
  const top = clientY - rect.top - (element.clientTop || 0);
  const cw = element.clientWidth;
  const ch = element.clientHeight;
  if (typeof cw !== 'number' || typeof ch !== 'number') return false;
  // Right-side vertical bar (LTR) or left-side bar (RTL), or a bottom horizontal bar.
  const gutterX = rect.width - cw - (element.clientLeft || 0) * 2;
  if (gutterX > 0 && (left >= cw || left < 0)) return true;
  const gutterY = rect.height - ch - (element.clientTop || 0) * 2;
  if (gutterY > 0 && top >= ch) return true;
  return false;
}

function defaultNow() {
  return typeof performance !== 'undefined' ? performance.now() : Date.now();
}

/**
 * Enable mouse drag-panning on a vertically scrollable element.
 * @param {HTMLElement} element the overflow-y:auto container
 * @param {object} [options] overrides for DEFAULTS, plus test hooks:
 *   now(), raf(cb), caf(id), setTimeout(cb, ms), clearTimeout(id),
 *   doc (event target for the one-shot click suppressor; default ownerDocument)
 * @returns {() => void} teardown
 */
export function attachDragPan(element, options = {}) {
  const opts = { ...DEFAULTS, ...options };
  const now = opts.now || defaultNow;
  const raf = opts.raf || (typeof requestAnimationFrame === 'function' ? requestAnimationFrame : null);
  const caf = opts.caf || (typeof cancelAnimationFrame === 'function' ? cancelAnimationFrame : () => {});
  const setT = opts.setTimeout || setTimeout;
  const clearT = opts.clearTimeout || clearTimeout;
  const doc = opts.doc || element.ownerDocument || null;
  const clickTarget = doc || element;

  let press = null; // { id, startY, startTop, dragging, samples }
  let fling = null; // { id, v, t }
  let suppressTimer = null;
  let suppressArmed = false;

  function setClass(on) {
    if (element.classList) element.classList[on ? 'add' : 'remove'](opts.className);
  }

  function stopFling() {
    if (fling) {
      if (fling.id != null) caf(fling.id);
      fling = null;
    }
  }

  function disarmClick() {
    suppressArmed = false;
    if (suppressTimer != null) {
      clearT(suppressTimer);
      suppressTimer = null;
    }
  }

  function armClick() {
    disarmClick();
    suppressArmed = true;
    suppressTimer = setT(() => {
      suppressTimer = null;
      suppressArmed = false;
    }, opts.clickSuppressMs);
  }

  function releaseCapture(id) {
    try {
      if (typeof element.hasPointerCapture === 'function' && element.hasPointerCapture(id)) {
        element.releasePointerCapture(id);
      }
    } catch { /* pointer already gone */ }
  }

  function endPress() {
    if (!press) return;
    const { id, dragging } = press;
    press = null;
    if (dragging) {
      setClass(false);
      releaseCapture(id);
    }
  }

  function clearSelection() {
    const win = doc && doc.defaultView;
    const sel = win && typeof win.getSelection === 'function' ? win.getSelection() : null;
    if (sel && typeof sel.removeAllRanges === 'function' && !sel.isCollapsed) sel.removeAllRanges();
  }

  function maxScroll() {
    return Math.max(0, (element.scrollHeight || 0) - (element.clientHeight || 0));
  }

  function scrollTo(top) {
    const clamped = Math.min(maxScroll(), Math.max(0, top));
    element.scrollTop = clamped;
    return clamped;
  }

  function releaseVelocity(samples, t) {
    const recent = samples.filter((s) => t - s.t <= opts.sampleWindow);
    if (recent.length < 2) return 0;
    const a = recent[0];
    const b = recent[recent.length - 1];
    const dt = b.t - a.t;
    if (dt <= 0) return 0;
    // Positive = finger moved up = content scrolls down.
    const v = (a.y - b.y) / dt;
    return Math.max(-opts.maxFlingVelocity, Math.min(opts.maxFlingVelocity, v));
  }

  function startFling(v) {
    if (!opts.momentum || !raf || Math.abs(v) < opts.minFlingVelocity) return;
    fling = { id: null, v, t: now() };
    const step = () => {
      if (!fling) return;
      const t = now();
      const dt = Math.max(1, Math.min(64, t - fling.t));
      fling.t = t;
      const before = element.scrollTop;
      const after = scrollTo(before + fling.v * dt);
      fling.v *= Math.pow(opts.friction, dt / 16);
      if (Math.abs(fling.v) < opts.stopVelocity || after === before) {
        fling = null;
        return;
      }
      fling.id = raf(step);
    };
    fling.id = raf(step);
  }

  function onPointerDown(e) {
    stopFling();
    disarmClick();
    if (press) endPress();
    if (opts.trustedOnly && e.isTrusted === false) return;
    if (e.pointerType !== 'mouse') return; // touch/pen keep native behaviour
    if (e.button !== 0) return;
    if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return;
    if (isPanExcluded(e.target, element)) return;
    if (isOnScrollbar(element, e.clientX, e.clientY)) return;
    press = {
      id: e.pointerId,
      startY: e.clientY,
      startTop: element.scrollTop,
      dragging: false,
      samples: [{ y: e.clientY, t: now() }],
    };
  }

  function onPointerMove(e) {
    if (!press || e.pointerId !== press.id) return;
    if (typeof e.buttons === 'number' && (e.buttons & 1) === 0) {
      // Button released somewhere we never heard about.
      endPress();
      return;
    }
    const dy = e.clientY - press.startY;
    if (!press.dragging) {
      if (Math.abs(dy) < opts.threshold) return;
      press.dragging = true;
      setClass(true);
      clearSelection();
      try {
        if (typeof element.setPointerCapture === 'function') element.setPointerCapture(press.id);
      } catch { /* pointer no longer active */ }
    }
    if (e.cancelable !== false && typeof e.preventDefault === 'function') e.preventDefault();
    scrollTo(press.startTop - dy);
    const t = now();
    press.samples.push({ y: e.clientY, t });
    if (press.samples.length > 20) press.samples.splice(0, press.samples.length - 20);
  }

  function onPointerUp(e) {
    if (!press || e.pointerId !== press.id) return;
    const wasDragging = press.dragging;
    const t = now();
    const samples = press.samples;
    if (wasDragging) samples.push({ y: e.clientY, t });
    endPress();
    if (wasDragging) {
      armClick();
      startFling(releaseVelocity(samples, t));
    }
  }

  function onPointerCancel(e) {
    if (!press || e.pointerId !== press.id) return;
    endPress();
  }

  function onLostCapture(e) {
    if (!press || e.pointerId !== press.id || !press.dragging) return;
    endPress();
  }

  function onClick(e) {
    if (!suppressArmed) return;
    disarmClick();
    e.preventDefault();
    if (typeof e.stopImmediatePropagation === 'function') e.stopImmediatePropagation();
    else if (typeof e.stopPropagation === 'function') e.stopPropagation();
  }

  function onSelectStart(e) {
    if (press && press.dragging) e.preventDefault();
  }

  function onDragStart(e) {
    // A mouse press we are tracking must not turn into native drag-and-drop
    // of a link/image; that would steal the gesture before the threshold.
    if (press) e.preventDefault();
  }

  function onUserScroll() {
    stopFling();
  }

  const listeners = [
    [element, 'pointerdown', onPointerDown, false],
    [element, 'pointermove', onPointerMove, false],
    [element, 'pointerup', onPointerUp, false],
    [element, 'pointercancel', onPointerCancel, false],
    [element, 'lostpointercapture', onLostCapture, false],
    [element, 'selectstart', onSelectStart, false],
    [element, 'dragstart', onDragStart, false],
    [element, 'wheel', onUserScroll, { passive: true }],
    [element, 'touchstart', onUserScroll, { passive: true }],
    [element, 'keydown', onUserScroll, false],
    [clickTarget, 'click', onClick, true],
  ];
  for (const [t, type, fn, o] of listeners) t.addEventListener(type, fn, o);

  return function teardown() {
    for (const [t, type, fn, o] of listeners) {
      t.removeEventListener(type, fn, typeof o === 'object' ? false : o);
    }
    stopFling();
    disarmClick();
    endPress();
    setClass(false);
  };
}
